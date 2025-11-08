# ai_fabric_planner_app.py
# Streamlit GUI for AI Fabric Planner (v13.24-GUI)
# - Embeds the v13.24 planner logic (equal-links, 1/2/3-tier indexed mesh, LC caps, optics per-end, PSU incl optics)
# - Adds 7800 power defaults (2x supervisors @ 78W, 6x fabric modules: 7804=424W, 7808=936W, 7812=1752W, 7816=3150W)
# - Web UI with live results and Excel export

import re
import io
from dataclasses import dataclass
from math import ceil
from typing import Tuple, Optional, Dict, List

import streamlit as st
import pandas as pd

# ---------------- Core Planner (v13.24) ----------------

DEVICE = {
    "7060": {"ports_800": 64, "max_lc": 1},   # 7060X6 fixed
    "7800": {"ports_800": 36, "max_lc": 16},  # 7800R4 per LC (36x800G each LC)
}

DEVICE_POWER_W = {
    "7060": {"base": 400.0, "per_port_800": 16.0, "per_lc": 0.0},
    "7800": {"base": 0.0, "per_port_800": 0.0, "per_lc": 1100.0},
}

FABRIC_7800_W_DEFAULTS = {
    "7804": 424.0,
    "7808": 936.0,
    "7812": 1752.0,
    "7816": 3150.0,
}
SUP_7800_DEFAULT_W = 78.0
SUP_7800_DEFAULT_COUNT = 2

PSU_W = {"7060": 2400, "7800": 3000}

OPTIC_W = {
    # 400G
    "dac-400g-cr4": 2.0, "aoc-400g": 8.0, "osfp-400g-vsr4": 8.0, "osfp-400g-fr4": 9.0, "osfp-400g-lr4": 10.0,
    # 800G
    "dac-800g-cr8": 3.0, "aoc-800g": 12.0, "osfp-800g-vsr8": 10.0, "osfp-800g-lr8": 14.0,
    "osfp-800g-lpo": 8.5, "osfp-800g-2vsr4": 16.0,
}

OPTIC_KEYS_GENERIC   = ["host", "leaf", "spine", "super"]
OPTIC_KEYS_HL_SPEC   = ["hosthl", "leafhl"]
OPTIC_KEYS_LS_SPEC   = ["leafls", "spinels"]
OPTIC_KEYS_SS_SPEC   = ["spiness", "superss"]
OPTIC_KEYS_ALL       = OPTIC_KEYS_GENERIC + OPTIC_KEYS_HL_SPEC + OPTIC_KEYS_LS_SPEC + OPTIC_KEYS_SS_SPEC

def ports_for(model: str, lc: int) -> int:
    if model == "7060": return DEVICE["7060"]["ports_800"]
    lc = max(1, min(lc, DEVICE["7800"]["max_lc"]))
    return DEVICE["7800"]["ports_800"] * lc

def links_per_800(rate: str) -> int:
    return {"800G": 1, "400G": 2, "100G": 8}[rate]

def link_cap(ports_800: int, rate: str) -> int:
    return ports_800 * links_per_800(rate)

def links_to_800g_ports(links: int, uplink_mode: str) -> int:
    if uplink_mode == "800G": return links
    if uplink_mode == "split": return (links + 1) // 2
    if uplink_mode == "same": return links
    return links

def is_cable(optic_key: Optional[str]) -> bool:
    if not optic_key: return False
    k = optic_key.lower()
    return k.startswith("dac-") or k.startswith("aoc-")

def optic_watts(optic_key: Optional[str]) -> float:
    return OPTIC_W.get((optic_key or "").lower(), 0.0)

@dataclass
class TierChoice:
    model: str
    lc: int = 1

@dataclass
class Plan:
    tiers: int
    leaves: int = 0
    spines: int = 0
    supers: int = 0
    leaf: Optional[TierChoice] = None
    spine: Optional[TierChoice] = None
    sup: Optional[TierChoice] = None
    hosts_per_leaf: int = 0
    m: int = 0
    n: int = 0
    mode: str = ""
    notes: str = ""
    spine_pods: int = 0
    spines_per_pod: int = 0
    super_pods: int = 0
    supers_per_pod: int = 0
    total_hosts: int = 0
    total_nics: int = 0

def leaf_caps(host_mode: str, uplink_mode: str, model: str, lc: int) -> Tuple[int, int, int, int]:
    P = ports_for(model, lc)
    Pd = P // 2
    Pu = P - Pd
    down_links = link_cap(Pd, host_mode)
    if uplink_mode == "same":
        up_links = link_cap(Pu, host_mode)
    elif uplink_mode == "800G":
        up_links = link_cap(Pu, "800G")
    elif uplink_mode == "split":
        up_links = link_cap(Pu, "400G")
    else:
        raise ValueError("uplink_mode must be same|800G|split")
    return down_links, up_links, Pd, Pu

def spine_total_link_cap(uplink_mode: str, model: str, lc: int) -> int:
    P = ports_for(model, lc)
    rate = "800G" if uplink_mode == "800G" else "400G" if uplink_mode == "split" else "800G"
    return link_cap(P, rate)

def super_total_link_cap(uplink_mode: str, model: str, lc: int) -> int:
    P = ports_for(model, lc)
    rate = "800G" if uplink_mode == "800G" else "400G" if uplink_mode == "split" else "800G"
    return link_cap(P, rate)

def _compute_L_leaves(total_nics: int, down_links_per_leaf: int,
                      hosts_are: str, nics_per_host: int,
                      host_attach: str, cohort_size: int) -> int:
    if down_links_per_leaf <= 0: return 10**9
    if hosts_are == "servers" and host_attach == "single-leaf":
        grouped = (down_links_per_leaf // nics_per_host) * nics_per_host
        if grouped == 0: return 10**9
        return ceil(total_nics / grouped)
    if hosts_are == "servers" and cohort_size > 0:
        C = cohort_size; H = nics_per_host
        if host_attach == "single-leaf":
            need_per_cohort = C * H
            cohorts_total = ceil((total_nics // H) / C)
            if down_links_per_leaf < need_per_cohort: return 10**9
            cohorts_per_leaf = down_links_per_leaf // need_per_cohort
            if cohorts_per_leaf == 0: return 10**9
            return ceil(cohorts_total / cohorts_per_leaf)
        if down_links_per_leaf < C: return 10**9
        cohorts_total = ceil((total_nics // H) / C)
        cohorts_per_leaf_lane = down_links_per_leaf // C
        if cohorts_per_leaf_lane == 0: return 10**9
        sets_needed = ceil(cohorts_total / cohorts_per_leaf_lane)
        return sets_needed * H
    return ceil(total_nics / down_links_per_leaf)

def plan_linecards_total(p: Plan) -> int:
    lc_leaf = (p.leaf.lc if p.leaf and p.leaf.model == "7800" else 1)
    lc_sp = (p.spine.lc if p.spine and p.spine.model == "7800" else 1)
    lc_su = (p.sup.lc if p.sup and p.sup.model == "7800" else 1)
    return lc_leaf * p.leaves + lc_sp * p.spines + lc_su * p.supers

def plan_device_tuple(p: Plan) -> tuple:
    return (p.leaves + p.spines + p.supers,
            plan_linecards_total(p),
            p.spines + p.supers,
            p.leaves)

def better(a: Optional[Plan], b: Optional[Plan]) -> Optional[Plan]:
    if a is None: return b
    if b is None: return a
    return a if plan_device_tuple(a) <= plan_device_tuple(b) else b

def plan_one_tier(total_nics: int, host_mode: str, leaf: TierChoice,
                  max_leaf_lc: int, hosts_are: str, nics_per_host: int,
                  host_attach: str, cohort_size: int) -> Optional[Plan]:
    down, _, _, _ = leaf_caps(host_mode, "same", leaf.model, leaf.lc)
    if leaf.model == "7800":
        per_lc_links_down = link_cap(ports_for("7800", 1)//2, host_mode)
        req_lc = ceil(total_nics / per_lc_links_down)
        if req_lc > DEVICE["7800"]["max_lc"] or req_lc > max_leaf_lc: return None
        leaf = TierChoice("7800", req_lc)
        down, _, _, _ = leaf_caps(host_mode, "same", "7800", req_lc)
    L = _compute_L_leaves(total_nics, down, hosts_are, nics_per_host, host_attach, cohort_size)
    if L > 1: return None
    return Plan(1, leaves=1, leaf=leaf, hosts_per_leaf=down, mode="1-tier",
                total_hosts=(total_nics // nics_per_host if hosts_are=="servers" else 0),
                total_nics=total_nics)

def plan_two_tier(total_nics: int, host_mode: str, uplink_mode: str,
                  leaf: TierChoice, spine: TierChoice, fanout: float,
                  max_spine_lc: int, hosts_are: str, nics_per_host: int,
                  host_attach: str, cohort_size: int,
                  minimize: bool) -> Optional[Plan]:
    down_leaf, up_leaf, _, _ = leaf_caps(host_mode, uplink_mode, leaf.model, leaf.lc)
    L = _compute_L_leaves(total_nics, down_leaf, hosts_are, nics_per_host, host_attach, cohort_size)
    need_eq = ceil(down_leaf / fanout)
    eq_per_link = 2 if uplink_mode == "800G" else 1
    uplinks_per_leaf_links = up_leaf
    best: Optional[Plan] = None
    for m in range(min(1024, uplinks_per_leaf_links), 0, -1):
        S_min = ceil(need_eq / (m * eq_per_link))
        S_max = uplinks_per_leaf_links // m
        if S_min < 1: S_min = 1
        if S_max < 1 or S_min > S_max: continue
        per_spine_intake_links = m * L
        per_lc_links = spine_total_link_cap(uplink_mode, spine.model, 1)
        req_lc = ceil(per_spine_intake_links / per_lc_links)
        if spine.model == "7800":
            if req_lc > DEVICE["7800"]["max_lc"] or req_lc > max_spine_lc: continue
        else:
            req_lc = 1
            if per_spine_intake_links > per_lc_links: continue
        cap_links = spine_total_link_cap(uplink_mode, spine.model, req_lc)
        if per_spine_intake_links > cap_links: continue
        S = S_min
        cand = Plan(2, leaves=L, spines=S, leaf=leaf, spine=TierChoice(spine.model, req_lc),
                    hosts_per_leaf=down_leaf, m=m, mode="2-tier(strict)", notes="equal-links enforced",
                    total_hosts=(total_nics // nics_per_host if hosts_are=='servers' else 0),
                    total_nics=total_nics)
        if not minimize: return cand
        best = better(best, cand)
    return best

def plan_three_tier_indexed_mesh(total_nics: int, host_mode: str, uplink_mode: str,
                                 leaf: TierChoice, spine: TierChoice, sup: TierChoice, fanout: float,
                                 spine_pods: int, spines_per_pod: int,
                                 super_pods: int, supers_per_pod: int,
                                 links_per_pair: int,
                                 max_spine_lc: int, max_super_lc: int,
                                 hosts_are: str, nics_per_host: int,
                                 host_attach: str, cohort_size: int,
                                 minimize: bool) -> Optional[Plan]:
    down_leaf, up_leaf, _, _ = leaf_caps(host_mode, uplink_mode, leaf.model, leaf.lc)
    L_total = _compute_L_leaves(total_nics, down_leaf, hosts_are, nics_per_host, host_attach, cohort_size)
    if min(spine_pods, spines_per_pod, super_pods, supers_per_pod) <= 0: return None
    S_total = spine_pods * spines_per_pod
    T_total = super_pods * supers_per_pod
    leaves_per_pod = ceil(L_total / spine_pods)

    need_eq = ceil(down_leaf / fanout)
    eq_per_link = 2 if uplink_mode == "800G" else 1
    m_min = max(1, ceil(need_eq / (spines_per_pod * eq_per_link)))
    m_max = up_leaf // spines_per_pod
    if m_max < 1: return None

    best: Optional[Plan] = None
    n = links_per_pair
    for m in range(m_max, m_min - 1, -1):
        per_spine_down_links = m * leaves_per_pod
        per_spine_up_links   = n * super_pods
        needed_spine_links   = per_spine_down_links + per_spine_up_links
        per_lc_links = spine_total_link_cap(uplink_mode, spine.model, 1)
        req_lc = ceil(needed_spine_links / per_lc_links)
        if spine.model == "7800":
            if req_lc > DEVICE["7800"]["max_lc"] or req_lc > max_spine_lc: continue
        else:
            req_lc = 1
            if needed_spine_links > per_lc_links: continue
        cap_links = spine_total_link_cap(uplink_mode, spine.model, req_lc)
        if needed_spine_links > cap_links: continue

        per_super_down_links = n * spine_pods
        per_su_lc_links = super_total_link_cap(uplink_mode, sup.model, 1)
        req_su_lc = ceil(per_super_down_links / per_su_lc_links)
        if sup.model == "7800":
            if req_su_lc > DEVICE["7800"]["max_lc"] or req_su_lc > max_super_lc: continue
        else:
            if per_super_down_links > per_su_lc_links: continue
            req_su_lc = 1

        cand = Plan(3, leaves=L_total, spines=S_total, supers=T_total,
                    leaf=leaf, spine=TierChoice(spine.model, req_lc), sup=TierChoice(sup.model, req_su_lc),
                    hosts_per_leaf=down_leaf, m=m, n=n, mode="3-tier(indexed-mesh)",
                    notes=f"indexed-mesh; host_attach={host_attach}; cohort_size={cohort_size}",
                    spine_pods=spine_pods, spines_per_pod=spines_per_pod,
                    super_pods=super_pods, supers_per_pod=supers_per_pod,
                    total_hosts=(total_nics // nics_per_host if hosts_are=='servers' else 0),
                    total_nics=total_nics)
        if not minimize: return cand
        best = better(best, cand)
    return best

def _resolve_optic(optic_map: Dict[str, str], key_specific: str, key_generic: str) -> Optional[str]:
    return optic_map.get(key_specific) or optic_map.get(key_generic)

def _assert_3tier(plan: "Plan"):
    if plan.tiers == 3:
        if not (plan.m > 0 and plan.n > 0 and plan.spine_pods > 0 and plan.super_pods > 0 and
                plan.spines_per_pod > 0 and plan.supers_per_pod > 0):
            raise ValueError("3-tier plan missing parameters.")

def count_links(plan: Plan, host_mode: str) -> Dict[str, int]:
    _assert_3tier(plan)
    host_leaf = plan.total_nics
    if plan.tiers == 1:
        return {"host_leaf": host_leaf, "leaf_spine": 0, "spine_super": 0}
    if plan.tiers == 2:
        leaf_spine = plan.leaves * plan.m * plan.spines
        return {"host_leaf": host_leaf, "leaf_spine": leaf_spine, "spine_super": 0}
    leaf_spine  = plan.leaves * plan.m * plan.spines_per_pod
    spine_super = plan.spines * plan.n * plan.super_pods
    return {"host_leaf": host_leaf, "leaf_spine": leaf_spine, "spine_super": spine_super}

def count_used_ports(plan: Plan, host_mode: str, uplink_mode: str) -> Dict[str, int]:
    _assert_3tier(plan)
    k = links_per_800(host_mode)
    L = max(1, plan.leaves)
    base = plan.total_nics // L
    extra = plan.total_nics % L
    down_ports_total = extra * ((base + 1 + k - 1) // k) + (L - extra) * ((base + k - 1) // k)
    if plan.tiers == 1:
        leaf_up_links_per_leaf = 0
    elif plan.tiers == 2:
        leaf_up_links_per_leaf = plan.m * plan.spines
    else:
        leaf_up_links_per_leaf = plan.m * plan.spines_per_pod
    leaf_up_ports_per_leaf = links_to_800g_ports(leaf_up_links_per_leaf, uplink_mode)
    used_leaf_ports_total = down_ports_total + leaf_up_ports_per_leaf * L
    avg_leaf_ports_per = (used_leaf_ports_total + L - 1) // L
    if plan.tiers == 1:
        used_spine_ports_total = used_super_ports_total = 0
    elif plan.tiers == 2:
        per_spine_down_links = plan.m * L
        per_spine_down_ports = links_to_800g_ports(per_spine_down_links, uplink_mode)
        used_spine_ports_total = per_spine_down_ports * plan.spines
        used_super_ports_total = 0
    else:
        leaves_per_pod = (L + plan.spine_pods - 1) // plan.spine_pods
        per_spine_down_links = plan.m * leaves_per_pod
        per_spine_up_links   = plan.n * plan.super_pods
        per_spine_down_ports = links_to_800g_ports(per_spine_down_links, uplink_mode)
        per_spine_up_ports   = links_to_800g_ports(per_spine_up_links, uplink_mode)
        used_spine_ports_total = (per_spine_down_ports + per_spine_up_ports) * plan.spines
        per_super_down_links = plan.n * plan.spine_pods
        per_super_down_ports = links_to_800g_ports(per_super_down_links, uplink_mode)
        used_super_ports_total = per_super_down_ports * plan.supers
    return {
        "leaf_ports_total": used_leaf_ports_total,
        "spine_ports_total": used_spine_ports_total,
        "super_ports_total": used_super_ports_total,
        "leaf_ports_per": avg_leaf_ports_per,
    }

def per_device_optics_watts_for_psu(plan: Plan, host_mode: str, uplink_mode: str,
                                    optic_map: Dict[str, str],
                                    count_ls_spine: bool,
                                    count_ss_both: bool,
                                    leafhl_breakout: bool) -> Dict[str, float]:
    links = count_links(plan, host_mode)
    L = max(1, plan.leaves)
    host_leaf_per_leaf_links = links["host_leaf"] // L if L else 0
    if plan.tiers == 2:
        leaf_spine_per_leaf = plan.m * plan.spines
        spine_ls_per_spine  = plan.m * L
        spine_super_per_spine = 0
        super_ss_per_super   = 0
    elif plan.tiers == 3:
        leaf_spine_per_leaf = plan.m * plan.spines_per_pod
        leaves_per_pod = (plan.leaves + plan.spine_pods - 1) // plan.spine_pods
        spine_ls_per_spine  = plan.m * leaves_per_pod
        spine_super_per_spine = plan.n * plan.super_pods
        super_ss_per_super   = plan.n * plan.spine_pods
    else:
        leaf_spine_per_leaf = 0
        spine_ls_per_spine = 0
        spine_super_per_spine = 0
        super_ss_per_super = 0

    hosthl_opt = _resolve_optic(optic_map, "hosthl", "host")
    leafhl_opt = _resolve_optic(optic_map, "leafhl", "leaf")
    leafls_opt = _resolve_optic(optic_map, "leafls", "leaf")
    spinels_opt= _resolve_optic(optic_map, "spinels", "spine")
    spiness_opt= _resolve_optic(optic_map, "spiness", "spine")
    superss_opt= _resolve_optic(optic_map, "superss", "super")

    if is_cable(hosthl_opt):
        leaf_hostleaf_psu_w = 0.5 * optic_watts(hosthl_opt) * host_leaf_per_leaf_links
    else:
        if leafhl_opt and not is_cable(leafhl_opt):
            modules = ceil(host_leaf_per_leaf_links / 2) if (leafhl_breakout and host_mode == "400G") else host_leaf_per_leaf_links
            leaf_hostleaf_psu_w = optic_watts(leafhl_opt) * modules
        else:
            leaf_hostleaf_psu_w = 0.0
    leaf_leafspine_psu_w = optic_watts(leafls_opt) * leaf_spine_per_leaf
    spine_leafspine_psu_w = optic_watts(spinels_opt) * spine_ls_per_spine if count_ls_spine else 0.0

    if is_cable(spiness_opt) or is_cable(superss_opt):
        cable_key = spiness_opt if is_cable(spiness_opt) else superss_opt
        per_link_cable_w = optic_watts(cable_key)
        spine_spinesuper_psu_w = 0.5 * per_link_cable_w * spine_super_per_spine
        super_spinesuper_psu_w = 0.5 * per_link_cable_w * super_ss_per_super
    else:
        spine_spinesuper_psu_w = optic_watts(spiness_opt) * spine_super_per_spine if count_ss_both else 0.0
        super_spinesuper_psu_w = optic_watts(superss_opt) * super_ss_per_super   if count_ss_both else 0.0

    return {
        "leaf_optics_w_per_device":  leaf_hostleaf_psu_w + leaf_leafspine_psu_w,
        "spine_optics_w_per_device": spine_leafspine_psu_w + spine_spinesuper_psu_w,
        "super_optics_w_per_device": super_spinesuper_psu_w,
    }

def device_power_w_components_7060(used_ports_800: int, base_w: float, per_port_w: float) -> Dict[str, float]:
    base = base_w
    lc_term = 0.0
    port_term = per_port_w * used_ports_800
    return {"base": base, "lc_term": lc_term, "port_term": port_term, "total": base + lc_term + port_term}

def device_power_w_components_7800(lc: int, sup_w: float, sup_count: int, fabric_w: float) -> Dict[str, float]:
    base = sup_count * sup_w + 6 * fabric_w
    lc_term = 1100.0 * lc
    port_term = 0.0
    return {"base": base, "lc_term": lc_term, "port_term": port_term, "total": base + lc_term}

def device_power_w_components(model: str, lc: int, used_ports_800: int,
                              power_cfg: Dict[str, float]) -> Dict[str, float]:
    if model == "7060":
        return device_power_w_components_7060(used_ports_800, power_cfg["7060_base"], power_cfg["7060_per_port"])
    else:
        return device_power_w_components_7800(lc, power_cfg["7800_sup"], power_cfg["7800_sup_count"],
                                              power_cfg["7800_fabric_sel"])

def device_power_w(model: str, lc: int, used_ports_800: int, power_cfg: Dict[str, float]) -> float:
    c = device_power_w_components(model, lc, used_ports_800, power_cfg)
    return c["total"]

def _kw(watts: float) -> float:
    return watts / 1000.0

def dev(ch: Optional[TierChoice]):
    if not ch: return "-"
    p = ports_for(ch.model, ch.lc)
    return f"7800R4 ({ch.lc} LC, {p}x800G)" if ch.model == "7800" else f"7060X6 ({p}x800G)"

def count_links_public(plan: Plan, host_mode: str) -> Dict[str, int]:
    return count_links(plan, host_mode)

def count_used_ports_public(plan: Plan, host_mode: str, uplink_mode: str) -> Dict[str, int]:
    return count_used_ports(plan, host_mode, uplink_mode)

def compute_power_and_optics(plan: Plan, host_mode: str, uplink_mode: str, optic_map: Dict[str, str],
                             psu_mode: str, psu_override_7060: Optional[int], psu_override_7800: Optional[int],
                             count_ls_spine: bool, count_ss_both: bool, leafhl_breakout: bool,
                             power_cfg: Dict[str, float]) -> Dict[str, float]:
    links = count_links(plan, host_mode)
    ports = count_used_ports(plan, host_mode, uplink_mode)

    leaf_per_w = device_power_w(plan.leaf.model, plan.leaf.lc, ports["leaf_ports_per"], power_cfg) if plan.leaf else 0.0
    spine_per_w = 0.0
    super_per_w = 0.0
    if plan.tiers >= 2 and plan.spines > 0:
        avg_spine_ports = ports["spine_ports_total"] // plan.spines if plan.spines else 0
        spine_per_w = device_power_w(plan.spine.model, plan.spine.lc, avg_spine_ports, power_cfg)
    if plan.tiers == 3 and plan.supers > 0:
        avg_super_ports = ports["super_ports_total"] // plan.supers if plan.supers else 0
        super_per_w = device_power_w(plan.sup.model, plan.sup.lc, avg_super_ports, power_cfg)

    hosthl_opt = optic_map.get("hosthl") or optic_map.get("host")
    leafhl_opt = optic_map.get("leafhl") or optic_map.get("leaf")
    leafls_opt = optic_map.get("leafls") or optic_map.get("leaf")
    spinels_opt= optic_map.get("spinels") or optic_map.get("spine")
    spiness_opt= optic_map.get("spiness") or optic_map.get("spine")
    superss_opt= optic_map.get("superss") or optic_map.get("super")

    optics_total_w = 0.0
    HL_links = links["host_leaf"]
    if hosthl_opt:
        optics_total_w += optic_watts(hosthl_opt) * HL_links
    if leafhl_opt:
        if is_cable(leafhl_opt):
            if not hosthl_opt or not is_cable(hosthl_opt):
                optics_total_w += optic_watts(leafhl_opt) * HL_links
        else:
            modules = ceil(HL_links / 2) if (leafhl_breakout and host_mode == "400G") else HL_links
            optics_total_w += optic_watts(leafhl_opt) * modules

    LS_links = links["leaf_spine"]
    if is_cable(leafls_opt) or is_cable(spinels_opt):
        cable_key = leafls_opt if is_cable(leafls_opt) else spinels_opt
        optics_total_w += optic_watts(cable_key) * LS_links
    else:
        if leafls_opt:  optics_total_w += optic_watts(leafls_opt)  * LS_links
        if spinels_opt: optics_total_w += optic_watts(spinels_opt) * LS_links

    SS_links = links["spine_super"]
    if is_cable(spiness_opt) or is_cable(superss_opt):
        cable_key = spiness_opt if is_cable(spiness_opt) else superss_opt
        optics_total_w += optic_watts(cable_key) * SS_links
    else:
        if spiness_opt: optics_total_w += optic_watts(spiness_opt) * SS_links
        if superss_opt: optics_total_w += optic_watts(superss_opt) * SS_links

    per_dev_optics = per_device_optics_watts_for_psu(plan, host_mode, uplink_mode, optic_map,
                                                     count_ls_spine, count_ss_both, leafhl_breakout)
    leaf_psu_watts_per_dev  = leaf_per_w  + per_dev_optics["leaf_optics_w_per_device"]
    spine_psu_watts_per_dev = spine_per_w + per_dev_optics["spine_optics_w_per_device"]
    super_psu_watts_per_dev = super_per_w + per_dev_optics["super_optics_w_per_device"]

    leaf_pw  = leaf_per_w  * plan.leaves
    spine_pw = spine_per_w * plan.spines
    super_pw = super_per_w * plan.supers
    device_total_only = leaf_pw + spine_pw + super_pw

    psu_override_leaf  = psu_override_7800 if plan.leaf.model  == "7800" else psu_override_7060
    psu_override_spine = psu_override_7800 if plan.spine and plan.spine.model == "7800" else psu_override_7060
    psu_override_super = psu_override_7800 if plan.sup   and plan.sup.model   == "7800" else psu_override_7060

    def required_psus(per_device_w: float, model: str, redundancy: str, override_w: Optional[int]=None) -> int:
        local_psu_w = override_w or PSU_W[model]
        need = ceil(per_device_w / local_psu_w) if local_psu_w > 0 else 0
        if redundancy == "N":      return max(1, need)
        if redundancy == "N+1":    return max(2, need + 1) if need >= 1 else 2
        if redundancy == "N+N":    return max(2, need * 2)
        return max(1, need)

    psu_per_leaf  = required_psus(leaf_psu_watts_per_dev,  plan.leaf.model,  psu_mode, psu_override_leaf)
    psu_per_spine = required_psus(spine_psu_watts_per_dev, plan.spine.model if plan.spine else "7060", psu_mode, psu_override_spine) if plan.spines else 0
    psu_per_super = required_psus(super_psu_watts_per_dev, plan.sup.model   if plan.sup   else "7060", psu_mode, psu_override_super) if plan.supers else 0

    return {
        "links_host_leaf": links["host_leaf"],
        "links_leaf_spine": links["leaf_spine"],
        "links_spine_super": links["spine_super"],
        "ports_leaf_total": ports["leaf_ports_total"],
        "ports_spine_total": ports["spine_ports_total"],
        "ports_super_total": ports["super_ports_total"],
        "per_leaf_device_w": leaf_per_w,
        "per_spine_device_w": spine_per_w,
        "per_super_device_w": super_per_w,
        "per_leaf_psu_device_w": leaf_psu_watts_per_dev,
        "per_spine_psu_device_w": spine_psu_watts_per_dev,
        "per_super_psu_device_w": super_psu_watts_per_dev,
        "psu_per_leaf": psu_per_leaf,
        "psu_per_spine": psu_per_spine,
        "psu_per_super": psu_per_super,
        "device_leaf_w": leaf_pw,
        "device_spine_w": spine_pw,
        "device_super_w": super_pw,
        "device_total_only_w": device_total_only,
        "optics_total_w": optics_total_w,
        "grand_total_w": device_total_only + optics_total_w,
    }

def plan_auto(total_nics: int, host_mode: str, uplink_mode: str,
              leaf: TierChoice, spine: TierChoice, sup: TierChoice,
              fanout: float, tiers: str,
              spine_pods: int, spines_per_pod: int, super_pods: int, supers_per_pod: int, links_per_pair: int,
              max_leaf_lc: int, max_spine_lc: int, max_super_lc: int,
              hosts_are: str, nics_per_host: int, host_attach: str, cohort_size: int,
              minimize: bool) -> Optional[Plan]:

    # 1-tier
    if tiers in ("auto", "1"):
        p1 = plan_one_tier(total_nics, host_mode,
                           TierChoice("7800", leaf.lc) if leaf.model == "7800" else leaf,
                           max_leaf_lc, hosts_are, nics_per_host, host_attach, cohort_size)
        if p1: return p1
        if tiers == "1": return None

    # 2-tier
    def try_multitier_with_auto_leaf_lc():
        candidates: List[Plan] = []
        def consider(p: Optional[Plan]):
            if p: candidates.append(p)
        def explore_with_leaf(leaf_choice: TierChoice):
            consider(plan_two_tier(total_nics, host_mode, uplink_mode, leaf_choice, spine, fanout,
                                   max_spine_lc, hosts_are, nics_per_host, host_attach,
                                   cohort_size, minimize))
            consider(plan_three_tier_indexed_mesh(total_nics, host_mode, uplink_mode, leaf_choice, spine, sup, fanout,
                                                  spine_pods, spines_per_pod, super_pods, supers_per_pod,
                                                  links_per_pair, max_spine_lc, max_super_lc, hosts_are,
                                                  nics_per_host, host_attach, cohort_size, minimize))
        if leaf.model != "7800" or leaf.lc > 1:
            explore_with_leaf(leaf)
        else:
            for lc in range(min(max_leaf_lc, DEVICE["7800"]["max_lc"]), 0, -1):
                explore_with_leaf(TierChoice("7800", lc))
        return min(candidates, key=lambda p: (p.leaves+p.spines+p.supers,
                                              plan_linecards_total(p),
                                              p.spines+p.supers, p.leaves)) if candidates else None

    if tiers in ("auto", "2", "3"):
        if leaf.model == "7800" and leaf.lc == 0:
            p = try_multitier_with_auto_leaf_lc()
        else:
            p = plan_two_tier(total_nics, host_mode, uplink_mode, leaf, spine, fanout,
                              max_spine_lc, hosts_are, nics_per_host, host_attach, cohort_size, minimize)
        if p: return p

    # 3-tier
    if tiers in ("auto", "3"):
        p3 = plan_three_tier_indexed_mesh(total_nics, host_mode, uplink_mode, leaf, spine, sup, fanout,
                                          spine_pods, spines_per_pod, super_pods, supers_per_pod,
                                          links_per_pair, max_spine_lc, max_super_lc,
                                          hosts_are, nics_per_host, host_attach, cohort_size, minimize)
        if p3: return p3

    return None

# ---------------- Streamlit UI ----------------

st.set_page_config(page_title="AI Fabric Planner", page_icon="🕸️", layout="wide")
st.title("🕸️ AI Fabric Planner — Web GUI")

with st.sidebar:
    st.header("Inputs")
    colA, colB = st.columns(2)
    hosts_are = colA.selectbox("Hosts are", ["nics", "servers"], index=0)
    nics_per_host = colB.selectbox("NICs per server", [6,8], index=1)
    hosts = st.number_input("Count (NICs or servers)", min_value=1, value=32000, step=1)

    host_mode = st.selectbox("Host NIC speed", ["400G", "800G"], index=0)
    uplink_mode = st.selectbox("Uplink mode", ["800G", "split", "same"], index=0,
                               help="800G = use 800G ports; split = 800G split 2x400G; same = mirror host speed")
    fanout = st.number_input("Max fanout (down:up)", min_value=1.0, value=1.0, step=0.5)
    tiers = st.selectbox("Tiers", ["auto", "1", "2", "3"], index=0)

    st.markdown("**Device choices**")
    col1, col2, col3 = st.columns(3)
    leaf_model = col1.selectbox("Leaf", ["7800", "7060"], index=0)
    spine_model = col2.selectbox("Spine", ["7800", "7060"], index=0)
    super_model = col3.selectbox("Superspine", ["7800", "7060"], index=0)

    st.markdown("**LC limits**")
    col4, col5, col6 = st.columns(3)
    leaf_lc_req = col4.number_input("Leaf LC (only if leaf=7800, 0=auto)", min_value=0, max_value=16, value=0)
    max_leaf_lc  = col4.number_input("Max Leaf LC", min_value=1, max_value=16, value=16)
    max_spine_lc = col5.number_input("Max Spine LC", min_value=1, max_value=16, value=16)
    max_super_lc = col6.number_input("Max Super LC", min_value=1, max_value=16, value=16)

    st.markdown("**3-tier (indexed mesh) topology**")
    col7, col8 = st.columns(2)
    spine_pods = col7.number_input("Spine Pods", min_value=1, value=16)
    spines_per_pod = col7.number_input("Spines per Pod", min_value=1, value=32)
    super_pods = col8.number_input("Super Pods", min_value=1, value=8)
    supers_per_pod = col8.number_input("Supers per Pod", min_value=1, value=32)
    links_per_pair = st.number_input("Links per (spine[i], super[i])", min_value=1, value=4)

    st.markdown("**Host attachment**")
    host_attach = st.selectbox("Server NIC attachment",
        ["single-leaf","same-spine-multi-leaf","multi-spine-multi-leaf"], index=2)
    cohort_size = st.number_input("Cohort size (0=off)", min_value=0, value=0)

    st.markdown("**Optics (per endpoint)**")
    st.caption("Leave blank to skip. Examples: hosthl=aoc-800g, leafhl=osfp-800g-2vsr4, leafls=osfp-800g-vsr8, spinels=osfp-800g-vsr8, spiness=osfp-800g-vsr8, superss=osfp-800g-vsr8")
    ocols = st.columns(3)
    hosthl = ocols[0].text_input("hosthl (Host→Leaf host end)", value="aoc-800g")
    leafhl = ocols[1].text_input("leafhl (Host→Leaf leaf end)", value="osfp-800g-2vsr4")
    leafls = ocols[2].text_input("leafls (Leaf→Spine leaf end)", value="osfp-800g-vsr8")
    spinels = ocols[0].text_input("spinels (Leaf→Spine spine end)", value="osfp-800g-vsr8")
    spiness = ocols[1].text_input("spiness (Spine→Super spine end)", value="osfp-800g-vsr8")
    superss = ocols[2].text_input("superss (Spine→Super super end)", value="osfp-800g-vsr8")

    st.markdown("**Optics counting options**")
    count_ls_spine = st.checkbox("Count spine-end optics on Leaf↔Spine in spine PSU", value=True)
    count_ss_both = st.checkbox("Count both ends on Spine↔Super in PSU", value=True)
    leafhl_breakout = st.checkbox("Leaf-host pluggable breakout (400G pairs use 1×800G)", value=True)

    st.markdown("**Power & PSU**")
    psu_redundancy = st.selectbox("PSU redundancy", ["N+1", "N", "N+N"], index=0)
    psu7060 = st.number_input("7060 PSU rating override (W, 0=default 2400)", min_value=0, value=0, step=100)
    psu7800 = st.number_input("7800 PSU rating override (W, 0=default 3000)", min_value=0, value=0, step=100)

    st.markdown("**7800 fabric / supervisor (defaults baked in)**")
    fabric_sel = st.selectbox("7800 Fabric", ["7804","7808","7812","7816"], index=3)
    sup_w = st.number_input("7800 Supervisor watts (each)", min_value=0.0, value=SUP_7800_DEFAULT_W, step=1.0)
    sup_count = st.number_input("7800 Supervisor count", min_value=1, value=SUP_7800_DEFAULT_COUNT)
    fab7804 = st.number_input("Fabric 7804 (W per module)", min_value=0.0, value=FABRIC_7800_W_DEFAULTS["7804"], step=10.0)
    fab7808 = st.number_input("Fabric 7808 (W per module)", min_value=0.0, value=FABRIC_7800_W_DEFAULTS["7808"], step=10.0)
    fab7812 = st.number_input("Fabric 7812 (W per module)", min_value=0.0, value=FABRIC_7800_W_DEFAULTS["7812"], step=10.0)
    fab7816 = st.number_input("Fabric 7816 (W per module)", min_value=0.0, value=FABRIC_7800_W_DEFAULTS["7816"], step=10.0)

    minimize = st.checkbox("Minimize chassis count", value=False)

# Build optic map
optic_map = {}
def set_opt(k,v):
    v = v.strip()
    if v: optic_map[k]=v
for k,v in [("hosthl",hosthl),("leafhl",leafhl),("leafls",leafls),("spinels",spinels),("spiness",spiness),("superss",superss)]:
    set_opt(k,v)

# Power config
fabric_defaults = {"7804": fab7804, "7808": fab7808, "7812": fab7812, "7816": fab7816}
sel_fabric_w = fabric_defaults[fabric_sel]
power_cfg = {
    "7060_base": DEVICE_POWER_W["7060"]["base"],
    "7060_per_port": DEVICE_POWER_W["7060"]["per_port_800"],
    "7800_sup": sup_w,
    "7800_sup_count": int(sup_count),
    "7800_fabric_sel": sel_fabric_w,
}

# NIC math
if hosts_are == "servers":
    total_nics = int(hosts) * int(nics_per_host)
    total_hosts = int(hosts)
else:
    total_nics = int(hosts)
    total_hosts = 0

leaf_lc = int(leaf_lc_req) if (leaf_model == "7800" and leaf_lc_req > 0) else 1
leaf_choice  = TierChoice(leaf_model, leaf_lc)
spine_choice = TierChoice(spine_model, 1)
super_choice = TierChoice(super_model, 1)

# Compute plan
plan = plan_auto(
    total_nics=total_nics, host_mode=host_mode, uplink_mode=uplink_mode,
    leaf=leaf_choice, spine=spine_choice, sup=super_choice,
    fanout=fanout, tiers=tiers,
    spine_pods=int(spine_pods), spines_per_pod=int(spines_per_pod),
    super_pods=int(super_pods), supers_per_pod=int(supers_per_pod),
    links_per_pair=int(links_per_pair),
    max_leaf_lc=int(max_leaf_lc), max_spine_lc=int(max_spine_lc), max_super_lc=int(max_super_lc),
    hosts_are=hosts_are, nics_per_host=int(nics_per_host), host_attach=host_attach, cohort_size=int(cohort_size),
    minimize=minimize,
)

# Results
st.header("Results")

if not plan:
    st.error("No feasible design with the current inputs.")
else:
    st.subheader("Topology")
    c1, c2, c3 = st.columns(3)
    c1.metric("Tiers", plan.tiers)
    c1.write(f"Mode: **{plan.mode}**")
    c1.write(plan.notes or "—")

    c2.metric("Leaves", plan.leaves)
    c2.write(f"Leaf: **{dev(plan.leaf)}**")

    c3.metric("Spines", plan.spines)
    if plan.tiers >= 2:
        c3.write(f"Spine: **{dev(plan.spine)}**")
    if plan.tiers == 3:
        st.metric("Supers", plan.supers)
        st.write(f"Super: **{dev(plan.sup)}**")

    st.markdown("---")
    st.write(f"**NICs (total):** {plan.total_nics}")
    if plan.total_hosts:
        st.write(f"**Servers (total):** {plan.total_hosts}")
    st.write(f"**Leaf down capacity (NIC links):** {plan.hosts_per_leaf}")
    if plan.m: st.write(f"**m (leaf→each spine in pod)** = {plan.m}")
    if plan.n: st.write(f"**n (spine[i]→each super[i])** = {plan.n}")
    if plan.tiers == 3:
        st.write(f"**Pods:** spine_pods={plan.spine_pods}, spines/pod={plan.spines_per_pod}, "
                 f"super_pods={plan.super_pods}, supers/pod={plan.supers_per_pod}")

    # Links and ports
    links = count_links_public(plan, host_mode)
    ports = count_used_ports_public(plan, host_mode, uplink_mode)

    st.subheader("Links")
    df_links = pd.DataFrame([
        {"Segment":"Host-Leaf (NIC links)", "Count": links["host_leaf"]},
        {"Segment":"Leaf-Spine",            "Count": links["leaf_spine"]},
        {"Segment":"Spine-Super",           "Count": links["spine_super"]},
    ])
    st.dataframe(df_links, use_container_width=True)

    st.subheader("Approx. Used 800G Ports")
    df_ports = pd.DataFrame([
        {"Layer":"Leaf",  "Total used 800G ports (approx)": ports["leaf_ports_total"]},
        {"Layer":"Spine", "Total used 800G ports (approx)": ports["spine_ports_total"]},
        {"Layer":"Super", "Total used 800G ports (approx)": ports["super_ports_total"]},
    ])
    st.dataframe(df_ports, use_container_width=True)

    # Power & PSU
    per = compute_power_and_optics(plan, host_mode, uplink_mode, optic_map,
                                   psu_redundancy, psu7060 or None, psu7800 or None,
                                   count_ls_spine, count_ss_both, leafhl_breakout, power_cfg)

    st.subheader("Per-Device Power (no optics)")
    ports_tmp = count_used_ports_public(plan, host_mode, uplink_mode)
    leaf_used_ports_avg = ports_tmp["leaf_ports_per"]
    def device_comp(model, lc, used_ports):
        if model == "7060":
            base, perport = DEVICE_POWER_W["7060"]["base"], DEVICE_POWER_W["7060"]["per_port_800"]
            tot = base + used_ports * perport
            return base, 0.0, used_ports*perport, tot
        else:
            base = power_cfg["7800_sup_count"]*power_cfg["7800_sup"] + 6*power_cfg["7800_fabric_sel"]
            lc_term = 1100.0*lc
            return base, lc_term, 0.0, base+lc_term

    leaf_base, leaf_lc_term, leaf_port_term, leaf_total = device_comp(plan.leaf.model, plan.leaf.lc, leaf_used_ports_avg)
    st.write(f"**Leaf** — base: {leaf_base:.1f} W, LC: {leaf_lc_term:.1f} W, ports: {leaf_port_term:.1f} W → **{leaf_total:.1f} W** ({_kw(leaf_total):.3f} kW)")
    if plan.spines > 0:
        spine_used_ports_avg = (ports_tmp["spine_ports_total"] // plan.spines) if plan.spines else 0
        sp_base, sp_lc_term, sp_port_term, sp_total = device_comp(plan.spine.model, plan.spine.lc, spine_used_ports_avg)
        st.write(f"**Spine** — base: {sp_base:.1f} W, LC: {sp_lc_term:.1f} W, ports: {sp_port_term:.1f} W → **{sp_total:.1f} W** ({_kw(sp_total):.3f} kW)")
    if plan.supers > 0:
        super_used_ports_avg = (ports_tmp["super_ports_total"] // plan.supers) if plan.supers else 0
        su_base, su_lc_term, su_port_term, su_total = device_comp(plan.sup.model, plan.sup.lc, super_used_ports_avg)
        st.write(f"**Super** — base: {su_base:.1f} W, LC: {su_lc_term:.1f} W, ports: {su_port_term:.1f} W → **{su_total:.1f} W** ({_kw(su_total):.3f} kW)")

    st.subheader("Per-Device Power (incl. optics for PSU sizing)")
    df_psu_dev = pd.DataFrame([
        {"Layer":"Leaf",  "Per device W": f"{per['per_leaf_psu_device_w']:.1f}",  "PSUs per device": per["psu_per_leaf"]},
        {"Layer":"Spine", "Per device W": f"{per['per_spine_psu_device_w']:.1f}", "PSUs per device": per["psu_per_spine"]},
        {"Layer":"Super", "Per device W": f"{per['per_super_psu_device_w']:.1f}", "PSUs per device": per["psu_per_super"]},
    ])
    st.dataframe(df_psu_dev, use_container_width=True)

    st.subheader("Totals")
    st.write(f"**Devices (chassis only):** {per['device_total_only_w']:.1f} W ({_kw(per['device_total_only_w']):.3f} kW)")
    st.write(f"**Optics total:** {per['optics_total_w']:.1f} W ({_kw(per['optics_total_w']):.3f} kW)")
    st.write(f"**Grand total:** {per['grand_total_w']:.1f} W ({_kw(per['grand_total_w']):.3f} kW)")

    # Excel export
    st.subheader("Export")
    # Devices sheet
    dev_rows = [
        ["Leaf", plan.leaves, plan.leaf.model, plan.leaf.lc if plan.leaf.model=="7800" else "-", dev(plan.leaf)],
        ["Spine", plan.spines, plan.spine.model if plan.spine else "-", plan.spine.lc if (plan.spine and plan.spine.model=="7800") else "-", dev(plan.spine) if plan.spine else "-"],
        ["Super", plan.supers, plan.sup.model if plan.sup else "-", plan.sup.lc if (plan.sup and plan.sup.model=="7800") else "-", dev(plan.sup) if plan.sup else "-"],
    ]
    df_devices = pd.DataFrame(dev_rows, columns=["Layer","Count","Model","LC/Chassis","Detail"])

    # Links sheet
    df_links_x = pd.DataFrame({
        "Segment":["Host-Leaf","Leaf-Spine","Spine-Super"],
        "Count":[links["host_leaf"], links["leaf_spine"], links["spine_super"]],
    })

    # Ports sheet
    df_ports_x = pd.DataFrame({
        "Layer":["Leaf","Spine","Super"],
        "Used 800G ports (approx)":[ports["leaf_ports_total"], ports["spine_ports_total"], ports["super_ports_total"]],
    })

    # Power sheet
    df_power = pd.DataFrame([
        ["Leaf (per device, PSU incl optics)", per["per_leaf_psu_device_w"], per["psu_per_leaf"]],
        ["Spine (per device, PSU incl optics)", per["per_spine_psu_device_w"], per["psu_per_spine"]],
        ["Super (per device, PSU incl optics)", per["per_super_psu_device_w"], per["psu_per_super"]],
        ["Devices total (chassis only)", per["device_total_only_w"], ""],
        ["Optics total", per["optics_total_w"], ""],
        ["Grand total", per["grand_total_w"], ""],
    ], columns=["Metric","Watts","PSUs/Device"])

    # Build Excel in-memory
    buf = io.BytesIO()
    with pd.ExcelWriter(buf, engine="openpyxl") as xw:
        df_devices.to_excel(xw, index=False, sheet_name="Devices")
        df_links_x.to_excel(xw, index=False, sheet_name="Links")
        df_ports_x.to_excel(xw, index=False, sheet_name="Ports")
        df_power.to_excel(xw, index=False, sheet_name="Power")
    st.download_button("⬇️ Download Excel", data=buf.getvalue(), file_name="ai_fabric_plan.xlsx", mime="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet")

    st.caption("Tip: Adjust inputs on the left and re-download to compare design options quickly.")
