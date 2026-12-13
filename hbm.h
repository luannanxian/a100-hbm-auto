/* SPDX-License-Identifier: GPL-2.0-only */
#ifndef GPU_UNLOCK_HBM_H
#define GPU_UNLOCK_HBM_H

#include <linux/io.h>

#define GU_HBM_POLL_MS 20
#define GU_HBM_IDLE_NS 30000000000ull
#define GU_HBM_FAULT_LATCH 1
#define GU_HBM_NO_FB_POLICY 1
#define GU_HBM_LIVE_IDLE_NDIV 28u
#define GU_HBM_RUNTIME_POLICY 1
#define GU_HBM_IDLE_MS_MIN 100u
#define GU_HBM_IDLE_MS_MAX 3600000u
#define GU_HBM_DIAGNOSTICS 1
#define GU_HBM_IDLE_NDIV 20u
#define GU_HBM_IDLE_PLDIV 1u
#define GU_HBM_IDLE_REFRESH 48u

enum gu_hbm_mode {
	GU_HBM_AUTO,
	GU_HBM_BUSY,
	GU_HBM_IDLE,
};

struct gu_hbm_policy {
	u32 ndiv, pldiv, refresh, idle_ms;
	enum gu_hbm_mode mode;
	bool stop_fb;
};

struct gu_hbm_counter {
	u32 mask[3], control, threshold, count, delta;
};

/* The first hard error survives later rollback/resume diagnostics. */
struct gu_hbm_failure {
	const char *reason, *phase;
	int error;
	u32 reg, value, clear_first, clear_last;
	unsigned int clear_polls;
	bool target_idle;
};

struct gu_hbm {
	struct gu_hbm_policy policy;
	struct gu_hbm_counter counter[16];
	u16 counters, active_counters;
	u32 fbpas, first_fbpa, busy_coeff, idle_coeff, busy_refresh[24];
	u64 sampled, quiet_since;
	bool profile, baseline, idle, fb_stopped;
	/* A hard failure must survive PM/reset bookkeeping without rearming. */
	bool faulted;
	bool restore_attempted;
	int fault_error, recovery_error;
	struct gu_hbm_failure first_failure;
	const char *phase;
	bool target_idle;
	u32 clear_first, clear_last;
	unsigned int clear_polls;
	/* Last failed hardware check, for the worker's rate-limited log. */
	const char *reason;
	u32 reg, value, coverage[3];
};

/* Called with PCI access held. Only poll and restore write registers. */
bool gu_hbm_booted(void __iomem *bar);
void gu_hbm_init(struct gu_hbm *hbm);
int gu_hbm_poll(struct gu_hbm *hbm, void __iomem *bar, u64 now);
int gu_hbm_restore(struct gu_hbm *hbm, void __iomem *bar);
void gu_hbm_reset(struct gu_hbm *hbm);
bool gu_hbm_idle_ms_valid(u32 idle_ms);
int gu_hbm_set_idle_ms(struct gu_hbm *hbm, u32 idle_ms);

struct pci_dev;
struct gu_hbm_worker;
struct gu_hbm_worker *gu_hbm_start(struct pci_dev *pdev);
void gu_hbm_remove(struct gu_hbm_worker *worker);

#endif
