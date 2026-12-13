# SPDX-License-Identifier: GPL-2.0-only
obj-m += a100_hbm_auto.o
a100_hbm_auto-y := a100_hbm_auto_main.o hbm.o hbm_work.o
ccflags-y += $(if $(shell grep -A 1 "pm_runtime_get_if_active" $(srctree)/include/linux/pm_runtime.h | grep "bool"),-DGU_PM_ACTIVE_HAS_IGNORE)
