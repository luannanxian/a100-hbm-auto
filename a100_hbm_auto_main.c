// SPDX-License-Identifier: GPL-2.0-only
/*
 * Unified HBM2e controller (1728 MHz boost + 756 MHz pll-only auto-idle)
 * for fuse-converted CMP 170HX -> A100 80GB PCIe (10de:20b5).
 */
#include <linux/module.h>
#include <linux/pci.h>
#include <linux/io.h>
#include <linux/err.h>
#include <linux/delay.h>

#include "hbm.h"
#include "registers.h"

static unsigned int busy_mhz = 1728;
module_param(busy_mhz, uint, 0444);
MODULE_PARM_DESC(busy_mhz, "Target busy HBM2e clock in MHz on load: 0=keep current, 1512, 1728 (default: 1728)");

#define GA100_VENDOR_ID      0x10de
#define GA100_A100_80G_PCIE  0x20b5
#define MAX_GPUS             16

#define PMC_BOOT_0           0x00000000u
#define P2P_SECURE_FUSE      0x00821030u

#define TRAP31_MATCH         0x0012247cu
#define TRAP31_MASK          0x001224fcu
#define TRAP31_DATA1         0x0012257cu
#define TRAP31_DATA2         0x001225fcu
#define TRAP31_ACTION        0x0012267cu
#define TRAP31_CFG           0x001226fcu
#define TRAP31_PLM           0x0012277cu

#define FBPA_BASE            0x00900000u
#define FBPA_STRIDE          0x00004000u
#define FBPA_CFG1            0x0204u
#define REFRESH_PLM          0x0168u
#define PLL_PLM              0x3c7cu
#define PLL_CFG              0x3c90u
#define PLL_COEFF            0x3c98u
#define PLL_LOCK             0x20u
#define PLL_BYPASS           0x400u
#define BCAST_REFRESH_PLM    0x009a0168u
#define BCAST_PLL_PLM        0x009a3c7cu
#define PLL_COEFF_MC2        0x0098bc98u
#define PRI_FENCE            0x001211fcu
#define FB_STOP_OUT          0x0010a7c0u
#define FB_STOP_IN           0x0010a7c4u
#define FB_STOP_BIT          (1u << 2)

struct gpu_slot {
	struct pci_dev *pdev;
	struct gu_hbm_worker *worker;
};

static struct gpu_slot gpus[MAX_GPUS];
static int gpu_count;

static bool readable(u32 v)
{
	return v != ~0u && (v & 0xfff00000u) != 0xbad00000u;
}

static bool plm_open(u32 v)
{
	return (v & 0xfff00000u) != 0xbad00000u && (v & GU_PLM_HOST_WRITE);
}

static int wait_all_fbpas(struct pci_dev *pdev, void __iomem *b,
			  u32 mask, u32 first_off, u32 target_coeff)
{
	int i, poll;
	u32 exp_cfg = PLL_LOCK | 1u;

	for (i = 0; i < 500; i++)
		readl(b + first_off + PLL_CFG);

	for (i = 0; i < 24; i++) {
		u32 off;

		if (!(mask & (1u << i)))
			continue;
		off = FBPA_BASE + i * FBPA_STRIDE;
		for (poll = 0; poll < 200000; poll++) {
			u32 cfg = readl(b + off + PLL_CFG);
			u32 c   = readl(b + off + PLL_COEFF);

			if (readable(cfg) &&
			    (cfg & (PLL_LOCK | 1u | PLL_BYPASS | (1u << 7))) == exp_cfg &&
			    c == target_coeff)
				break;
		}
		if (poll == 200000) {
			pci_err(pdev, "a100_hbm_auto: lock timeout on FBPA %d target=0x%08x\n",
				i, target_coeff);
			return -ETIMEDOUT;
		}
	}
	return 0;
}

static int unlock_plm_via_trap31(struct pci_dev *pdev, void __iomem *b,
				 u32 bcast_addr, u32 verify_addr, const char *name)
{
	u32 plm = readl(b + TRAP31_PLM);
	u32 s_match, s_mask, s_d1, s_d2, s_act, s_cfg;
	u32 after;

	if (plm != 0xffffffffu) {
		pci_err(pdev, "a100_hbm_auto: TRAP31_PLM=0x%08x not open, cannot unlock %s\n", plm, name);
		return -EACCES;
	}

	s_match = readl(b + TRAP31_MATCH);
	s_mask  = readl(b + TRAP31_MASK);
	s_d1    = readl(b + TRAP31_DATA1);
	s_d2    = readl(b + TRAP31_DATA2);
	s_act   = readl(b + TRAP31_ACTION);
	s_cfg   = readl(b + TRAP31_CFG);

	writel(0, b + TRAP31_ACTION);
	writel(0xc0000000u, b + TRAP31_DATA1);
	writel(0, b + TRAP31_DATA2);
	writel(0x0001c010u, b + TRAP31_CFG);
	writel(bcast_addr, b + TRAP31_MATCH);
	writel(0xfc000000u, b + TRAP31_MASK);
	writel(0x00100000u, b + TRAP31_ACTION);

	writel(0xffffffffu, b + bcast_addr);
	wmb();

	writel(0, b + TRAP31_ACTION);
	writel(s_cfg, b + TRAP31_CFG);
	writel(s_d2, b + TRAP31_DATA2);
	writel(s_d1, b + TRAP31_DATA1);
	writel(s_mask, b + TRAP31_MASK);
	writel(s_match, b + TRAP31_MATCH);
	writel(s_act, b + TRAP31_ACTION);

	after = readl(b + verify_addr);
	if (!plm_open(after)) {
		pci_err(pdev, "a100_hbm_auto: failed to unlock %s (readback=0x%08x)\n", name, after);
		return -EIO;
	}
	pci_info(pdev, "a100_hbm_auto: unlocked %s via TRAP31 (readback=0x%08x)\n", name, after);
	return 0;
}

static int step_hbm_clock(struct pci_dev *pdev, void __iomem *b,
			  u32 mask, u32 first_off, int active_cnt, unsigned int want_ndiv)
{
	u32 coeff = readl(b + first_off + PLL_COEFF);
	u32 cfg   = readl(b + first_off + PLL_CFG);
	u32 req, ack, cur_ndiv, orig_coeff;
	int ret = 0;

	if (!readable(coeff) || (coeff & 0x3f00ffu) != 0x00010001u)
		return -EINVAL;
	if (!readable(cfg) || (cfg & (PLL_LOCK | 1u | PLL_BYPASS | (1u << 7))) != (PLL_LOCK | 1u))
		return -EBUSY;

	cur_ndiv = (coeff >> 8) & 0xffu;
	if (cur_ndiv == want_ndiv) {
		pci_info(pdev, "a100_hbm_auto: already at %u MHz (coeff=0x%08x, %d FBPAs)\n",
			 cur_ndiv * 27u, coeff, active_cnt);
		return 0;
	}

	req = readl(b + FB_STOP_OUT);
	ack = readl(b + FB_STOP_IN);
	if (!readable(req) || !readable(ack) || ((req | ack) & FB_STOP_BIT))
		return -EBUSY;

	orig_coeff = coeff;
	while (cur_ndiv != want_ndiv) {
		u32 next_ndiv, next_coeff;

		if (want_ndiv > cur_ndiv)
			next_ndiv = (cur_ndiv + 2 <= want_ndiv) ? (cur_ndiv + 2) : want_ndiv;
		else
			next_ndiv = (cur_ndiv >= want_ndiv + 2) ? (cur_ndiv - 2) : want_ndiv;

		next_coeff = (orig_coeff & ~0xff00u) | (next_ndiv << 8);
		writel(next_coeff, b + PLL_COEFF_MC2);
		writel(0, b + PRI_FENCE);
		ndelay(20);

		ret = wait_all_fbpas(pdev, b, mask, first_off, next_coeff);
		if (ret) {
			pci_err(pdev, "a100_hbm_auto: step to %u MHz failed, rolling back\n", next_ndiv * 27u);
			writel(orig_coeff, b + PLL_COEFF_MC2);
			writel(0, b + PRI_FENCE);
			ndelay(20);
			wait_all_fbpas(pdev, b, mask, first_off, orig_coeff);
			return ret;
		}
		cur_ndiv = next_ndiv;
		msleep(20);
	}

	pci_info(pdev, "a100_hbm_auto: locked %d/%d FBPAs at %u MHz (coeff=0x%08x)\n",
		 active_cnt, active_cnt, cur_ndiv * 27u, readl(b + first_off + PLL_COEFF));
	return 0;
}

static int prepare_gpu(struct pci_dev *pdev, unsigned int want_ndiv)
{
	resource_size_t bar0_phys = pci_resource_start(pdev, 0);
	resource_size_t bar0_len  = pci_resource_len(pdev, 0);
	void __iomem *b;
	u32 boot0, p2p_sec, mask = 0, first_off = 0, pll_plm, ref_plm;
	int i, active_cnt = 0, ret = 0;

	if (!bar0_phys || bar0_len < 0x1000000)
		return -ENODEV;

	b = ioremap(bar0_phys, 0x1000000);
	if (!b)
		return -ENOMEM;

	boot0 = readl(b + PMC_BOOT_0);
	if (!readable(boot0) || ((boot0 >> 20) & 0x1ffu) != 0x170u) {
		ret = -ENODEV;
		goto out;
	}

	p2p_sec = readl(b + P2P_SECURE_FUSE);
	if (!readable(p2p_sec) || p2p_sec == 0) {
		pci_info(pdev, "a100_hbm_auto: genuine factory A100 (0x821030=0x%08x), skipping\n", p2p_sec);
		ret = -ENODEV;
		goto out;
	}

	for (i = 0; i < 24; i++) {
		u32 off = FBPA_BASE + i * FBPA_STRIDE;
		u32 cfg1 = readl(b + off + FBPA_CFG1);
		if (readable(cfg1) && cfg1 != 0) {
			if (!mask)
				first_off = off;
			mask |= 1u << i;
			active_cnt++;
		}
	}
	if (!mask) {
		ret = -EIO;
		goto out;
	}

	pll_plm = readl(b + first_off + PLL_PLM);
	if (!plm_open(pll_plm)) {
		ret = unlock_plm_via_trap31(pdev, b, BCAST_PLL_PLM, first_off + PLL_PLM, "HBM PLL_PLM");
		if (ret)
			goto out;
	}

	ref_plm = readl(b + first_off + REFRESH_PLM);
	if (!plm_open(ref_plm)) {
		ret = unlock_plm_via_trap31(pdev, b, BCAST_REFRESH_PLM, first_off + REFRESH_PLM, "HBM REFRESH_PLM");
		if (ret)
			goto out;
	}

	if (want_ndiv) {
		ret = step_hbm_clock(pdev, b, mask, first_off, active_cnt, want_ndiv);
		if (ret)
			goto out;
	}

out:
	iounmap(b);
	return ret;
}

static int __init a100_hbm_auto_init(void)
{
	struct pci_dev *pdev = NULL;
	unsigned int want_ndiv = 0;
	int ret;

	if (busy_mhz == 0)
		want_ndiv = 0;
	else if (busy_mhz == 1512)
		want_ndiv = 56;
	else if (busy_mhz == 1728)
		want_ndiv = 64;
	else {
		pr_err("a100_hbm_auto: unsupported busy_mhz=%u (allowed: 0, 1512, 1728)\n", busy_mhz);
		return -EINVAL;
	}

	while ((pdev = pci_get_device(GA100_VENDOR_ID, GA100_A100_80G_PCIE, pdev)) != NULL) {
		struct gu_hbm_worker *worker;

		if (gpu_count >= MAX_GPUS) {
			pci_dev_put(pdev);
			break;
		}
		ret = prepare_gpu(pdev, want_ndiv);
		if (ret == -ENODEV)
			continue;
		if (ret) {
			pci_dev_put(pdev);
			goto fail;
		}
		worker = gu_hbm_start(pdev);
		if (IS_ERR(worker)) {
			ret = PTR_ERR(worker);
			pci_dev_put(pdev);
			goto fail;
		}
		gpus[gpu_count].pdev = pci_dev_get(pdev);
		gpus[gpu_count].worker = worker;
		gpu_count++;
	}

	if (!gpu_count)
		pr_info("a100_hbm_auto: no converted 10de:20b5 GPU attached\n");
	else
		pr_info("a100_hbm_auto: attached %d GPU(s) (busy_mhz=%u)\n", gpu_count, busy_mhz);
	return 0;

fail:
	while (gpu_count > 0) {
		gpu_count--;
		gu_hbm_remove(gpus[gpu_count].worker);
		pci_dev_put(gpus[gpu_count].pdev);
	}
	return ret;
}

static void __exit a100_hbm_auto_exit(void)
{
	while (gpu_count > 0) {
		gpu_count--;
		gu_hbm_remove(gpus[gpu_count].worker);
		pci_dev_put(gpus[gpu_count].pdev);
	}
	pr_info("a100_hbm_auto: unloaded and restored all GPUs\n");
}

module_init(a100_hbm_auto_init);
module_exit(a100_hbm_auto_exit);
MODULE_LICENSE("GPL");
MODULE_DESCRIPTION("Unified 1728 MHz + 756 MHz auto-idle HBM2e controller for converted A100 (0x20B5)");
