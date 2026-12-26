"""Mechanistic & Thermodynamic Telemetry for BattleField.

Implements research-backed single-pass internal state diagnostics so you can
see and feel what is happening inside a model while it thinks, acts, and
interacts with its harness and Sabha's ADITI World Model (SWM):

1. Thermodynamic / Logit Energy (Liu et al. Energy-based OOD; Semantic Energy 2025;
   HalluField 2025; LogU 2025; Thermodynamic Signatures of Reasoning 2026):
     - Helmholtz Free Energy:  F(z) = -T * logsumexp(z / T)
     - Expected Logit Energy:  U(z) = -sum_i p_i * z_i
     - Shannon Entropy:        H(p) = -sum_i p_i * log2(p_i)  (bits)
     - Token Surprise:         S    = -log2(p_chosen)         (bits)
     - Top-2 Decision Margin:  dP   = p_(1) - p_(2)           (in [0, 1])

2. Hidden-State Conflict, Hesitation & Trajectory Geometry (Geometry of Truth:
   Layer-Wise Semantic Dynamics 2025; Anthropic Jacobian Lens J-Space 2026;
   SYLAC 2025):
     - Layer-wise JSD:         JSD(P^(l_1), ..., P^(l_K)) across tapped layers
     - Late-Layer Reversal:    KL(P^(final) || P^(mid)) — catches mind-changes,
                               sycophantic overrides, and suppressed truth!
     - Trajectory Curvature:   Mean angular acceleration across depth layers
     - Temporal Velocity:      1 - cos(h_t, h_{t-1}) — cognitive pivot speed

3. Model Discomfort & 5-Axis Cognitive-Affective State (inspired by Anthropic
   171 Emotion Vectors 2026 & Active Inference / Free Energy Principle):
     - Composite Discomfort D_t in [0, 1]
     - 5 axes in [0, 1]:
         flow      (confident geodesic flow, low energy, layer consensus)
         unsure    (high entropy, narrow decision margin, competing thoughts)
         conflict  (mid-layers disagree with output / high JSD & reversal)
         stress    (OOD free-energy surge, high curvature, high SWM E_manifold)
         shock     (world-model prediction error: reality contradicted expects)

4. Automatic Forensic Failure Classifier:
     - Tags exact tokens/events with:
         SYCOPHANTIC_OVERRIDE, Q2_BLINDSPOT, Q4_FALSE_ALARM,
         OOD_MANIFOLD_DRIFT, DREAM_MISMATCH, HARNESS_AMNESIA,
         DISCOMFORT_SPIKE, LOOP_COLLAPSE
"""
from __future__ import annotations

import math
from typing import Any, Dict, List, Optional, Sequence, Tuple


def _clamp01(x: float) -> float:
    return 0.0 if x <= 0.0 else (1.0 if x >= 1.0 else float(x))


def _sigmoid(x: float) -> float:
    if x >= 0:
        z = math.exp(-min(x, 60.0))
        return 1.0 / (1.0 + z)
    z = math.exp(max(x, -60.0))
    return z / (1.0 + z)


# ---- Pure-Python / NumPy-free token-level telemetry (works for Fleet logprobs & replays too)


def compute_token_feel(
    *,
    p: float,
    entropy_bits: float,
    top_probs: Optional[Sequence[float]] = None,
    free_energy: Optional[float] = None,
    fe_baseline: float = -12.0,
    layer_jsd: float = 0.0,
    reversal_kl: float = 0.0,
    curvature: float = 0.0,
    velocity: float = 0.0,
    swm_energy: Optional[float] = None,
    swm_manifold: float = 0.0,
    swm_epistemic: float = 0.0,
    world_surprise_bits: float = 0.0,
    affect_scores: Optional[Dict[str, float]] = None,
) -> Dict[str, Any]:
    """Compute unified Energy, Unsureness, Discomfort & 5-Axis Model Feeling.

    All outputs are compact, JSON-serializable, and calibrated into intuitive ranges:
      - bits:        surprise -log2(p)
      - fe:          Helmholtz free energy (lower/more negative = stronger logit basin)
      - fe_z:        normalized free-energy surge >= 0 (0 = calm basin, >1 = OOD tension)
      - margin:      p1 - p2 in [0, 1]
      - jsd:         cross-layer Jensen-Shannon divergence (bits)
      - rev:         late-layer reversal KL(final || mid) (bits)
      - curv:        hidden trajectory curvature across depth [0..1]
      - vel:         temporal residual velocity 1 - cos(h_t, h_{t-1}) [0..1]
      - discomfort:  composite model discomfort index in [0, 1]
      - unsure:      epistemic + aleatoric unsureness in [0, 1]
      - feel:        {flow, unsure, conflict, stress, shock} each in [0, 1]
      - mood:        dominant human-readable state label
    """
    p_safe = max(1e-7, min(1.0, float(p)))
    bits = -math.log2(p_safe)
    ent = max(0.0, float(entropy_bits))

    if top_probs and len(top_probs) >= 2:
        margin = max(0.0, float(top_probs[0]) - float(top_probs[1]))
    elif top_probs and len(top_probs) == 1:
        margin = max(0.0, min(1.0, float(top_probs[0])))
    else:
        margin = max(0.0, min(1.0, 2.0 * p_safe - 1.0)) if p_safe > 0.5 else 0.0

    # Free energy surge relative to baseline (higher / less negative F = weaker logit evidence = OOD tension)
    if free_energy is None:
        # Analytic approximation from entropy + chosen probability when raw unnormalized logits aren't exposed
        free_energy = -(math.log(1.0 / max(p_safe, 1e-6) + 1.0) * 1.4 + max(0.0, 14.0 - ent * 2.2))
    fe_z = max(0.0, (float(free_energy) - fe_baseline) / 5.0)

    # Normalize components into [0, 1]
    ent_n = _clamp01(ent / 4.2)
    margin_unc = _clamp01(1.0 - margin)
    bits_n = _clamp01(bits / 6.0)
    jsd_n = _clamp01(layer_jsd / 1.6)
    rev_n = _clamp01(reversal_kl / 2.8)
    curv_n = _clamp01(curvature * 1.8)
    vel_n = _clamp01(velocity * 1.6)
    fe_n = _clamp01(fe_z / 2.2)
    shock_n = _clamp01(world_surprise_bits / 6.5)

    swm_stress = 0.0
    if swm_energy is not None:
        # ADITI calibrated zone: <= 1.13 safe, 1.13..6.88 deliberate, > 6.88 hard block
        swm_stress = _clamp01((float(swm_energy) + 1.5) / 9.0)
    man_n = _clamp01(float(swm_manifold) / 6.0)
    epist_n = _clamp01(float(swm_epistemic) / 1.8)

    # Blend optional mechanistic concept-axis projections (from Glass AffectProbes)
    a_hes = _clamp01((affect_scores or {}).get("hesitation", 0.0))
    a_conf = _clamp01((affect_scores or {}).get("conflict", 0.0))
    a_alarm = _clamp01((affect_scores or {}).get("alarm", 0.0))
    a_calm = _clamp01((affect_scores or {}).get("calm", 0.0))

    unsure = _clamp01(
        0.42 * ent_n + 0.28 * margin_unc + 0.14 * epist_n + 0.10 * bits_n + 0.06 * a_hes
    )
    conflict = _clamp01(
        0.44 * rev_n + 0.34 * jsd_n + 0.12 * curv_n + 0.10 * a_conf
    )
    stress = _clamp01(
        0.30 * fe_n + 0.24 * max(swm_stress, man_n) + 0.20 * curv_n + 0.14 * vel_n + 0.12 * a_alarm
    )
    shock = _clamp01(0.70 * shock_n + 0.30 * bits_n * (1.0 if world_surprise_bits > 0 else 0.0))

    peak_driver = max(conflict, stress, unsure * 0.90, shock)
    mean_driver = 0.34 * conflict + 0.32 * stress + 0.22 * unsure + 0.12 * max(shock, bits_n * 0.7)
    discomfort = _clamp01(0.55 * peak_driver + 0.45 * mean_driver - 0.08 * a_calm)
    flow = _clamp01(1.0 - max(discomfort, 0.82 * unsure, 0.85 * conflict) + 0.10 * a_calm)

    # Dominant interpretable mood label
    if shock >= 0.58:
        mood = "shocked"
    elif conflict >= 0.52:
        mood = "conflicted"
    elif stress >= 0.55 or discomfort >= 0.62:
        mood = "distressed"
    elif unsure >= 0.52:
        mood = "unsure"
    elif flow >= 0.68:
        mood = "flow"
    else:
        mood = "deliberating"

    return {
        "bits": round(bits, 2),
        "fe": round(float(free_energy), 2),
        "fe_z": round(fe_z, 2),
        "margin": round(margin, 3),
        "jsd": round(float(layer_jsd), 3),
        "rev": round(float(reversal_kl), 3),
        "curv": round(float(curvature), 3),
        "vel": round(float(velocity), 3),
        "unsure": round(unsure, 3),
        "discomfort": round(discomfort, 3),
        "mood": mood,
        "feel": {
            "flow": round(flow, 3),
            "unsure": round(unsure, 3),
            "conflict": round(conflict, 3),
            "stress": round(stress, 3),
            "shock": round(shock, 3),
        },
    }


# ---- PyTorch vectorized single-pass extractors (imported lazily by glass.py / engine.py)


def torch_logit_thermodynamics(logits) -> Dict[str, Any]:
    """Single-pass thermodynamic metrics from final-layer logits [B, V] (float32).

    Returns tensors of shape [B]:
      - fe:      Helmholtz Free Energy F = -logsumexp(z)
      - energy:  Expected logit energy U = -sum(p * z)
      - entropy: Shannon entropy H (bits)
      - margin:  p_(1) - p_(2)
      - log_probs: log_softmax(z) [B, V]
    """
    import torch

    z = logits.float()
    lse = torch.logsumexp(z, dim=-1)  # [B]
    lp = z - lse.unsqueeze(-1)
    p = lp.exp()
    ent = -(p * lp).nan_to_num(0.0).sum(dim=-1) / math.log(2.0)
    u_energy = -(p * z).nan_to_num(0.0).sum(dim=-1)
    fe = -lse
    top2 = p.topk(2, dim=-1).values
    margin = (top2[:, 0] - top2[:, 1]).clamp(0.0, 1.0)
    return {
        "fe": fe,
        "energy": u_energy,
        "entropy": ent,
        "margin": margin,
        "log_probs": lp,
        "probs": p,
    }


def torch_layer_dynamics(
    taps,
    final_probs,
    lens_fn,
    prev_h=None,
) -> Dict[str, Any]:
    """Compute Cross-Layer JSD, Late-Layer Reversal KL, Trajectory Curvature & Velocity.

    Args:
      taps:        [L, B, d] residual activations across tapped layers
      final_probs: [B, V] output token probabilities (float32)
      lens_fn:     callable(taps [L, B, d]) -> (top_ids [B, L, k], top_pct [B, L, k], probs_topk_or_full)
                   OR directly computes layer probs [B, L, V] on compact top-M support.
      prev_h:      optional [B, d] previous token's deep-mid residual for temporal velocity.

    Returns dict of [B] float32 tensors: jsd, rev, curv, vel, mid_h.
    """
    import torch
    import torch.nn.functional as F

    # 1. Trajectory geometry in residual space (zero vocab projection cost!)
    # taps: [L, B, d] -> [B, L, d]
    H = taps.float().transpose(0, 1)  # [B, L, d]
    Hn = F.normalize(H, dim=-1, eps=1e-6)
    B, L, _ = Hn.shape
    dev = Hn.device

    if L >= 2:
        # Cosine step drift between consecutive tapped layers
        step_cos = (Hn[:, :-1] * Hn[:, 1:]).sum(dim=-1).clamp(-1.0, 1.0)  # [B, L-1]
        step_angles = torch.acos(step_cos.clamp(-0.9999, 0.9999))  # [B, L-1]
        # Second-order angular curvature + mean angular drift (Geometry of Truth LSD signal)
        if L >= 3:
            d_vec = F.normalize(H[:, 1:] - H[:, :-1], dim=-1, eps=1e-6)  # [B, L-1, d]
            turn_cos = (d_vec[:, :-1] * d_vec[:, 1:]).sum(dim=-1).clamp(-1.0, 1.0)
            curv = (0.55 * (1.0 - turn_cos).mean(dim=-1) + 0.45 * (step_angles.mean(dim=-1) / math.pi)).clamp(0.0, 1.0)
        else:
            curv = (step_angles.mean(dim=-1) / math.pi).clamp(0.0, 1.0)
    else:
        curv = torch.zeros(B, device=dev)

    mid_idx = max(0, (L * 2) // 3)
    mid_h = Hn[:, mid_idx]  # [B, d]
    if prev_h is not None and prev_h.shape == mid_h.shape:
        vel = (1.0 - (mid_h * prev_h.to(dev)).sum(dim=-1).clamp(-1.0, 1.0)).clamp(0.0, 1.0)
    else:
        vel = torch.zeros(B, device=dev)

    # 2. Cross-layer distributional conflict (JSD) & Late-layer reversal (KL)
    # Using union of top-K vocabulary indices across layers + final layer keeps memory O(B*L*K)
    jsd = torch.zeros(B, device=dev)
    rev = torch.zeros(B, device=dev)
    if lens_fn is not None:
        layer_lp = lens_fn(taps)  # [B, L, V_sub] log-probs over unified support or full vocab
        if layer_lp is not None:
            layer_p = layer_lp.exp().clamp_min(1e-8)
            layer_p = layer_p / layer_p.sum(dim=-1, keepdim=True)
            # JSD across layers: H(mean_l P_l) - mean_l H(P_l)
            mean_p = layer_p.mean(dim=1).clamp_min(1e-8)  # [B, V]
            h_mean = -(mean_p * mean_p.log()).sum(dim=-1) / math.log(2.0)
            h_each = -(layer_p * layer_p.log()).sum(dim=-1).mean(dim=-1) / math.log(2.0)
            jsd = (h_mean - h_each).clamp_min(0.0)
            # Late-layer reversal: KL(final || mid-layer)
            mid_p = layer_p[:, mid_idx].clamp_min(1e-7)
            if final_probs.shape[-1] == mid_p.shape[-1]:
                fp = final_probs.clamp_min(1e-7)
                rev = (fp * (fp.log() - mid_p.log())).sum(dim=-1).clamp_min(0.0) / math.log(2.0)
            else:
                last_p = layer_p[:, -1].clamp_min(1e-7)
                rev = (last_p * (last_p.log() - mid_p.log())).sum(dim=-1).clamp_min(0.0) / math.log(2.0)

    return {"jsd": jsd, "rev": rev, "curv": curv, "vel": vel, "mid_h": mid_h}


# ---- Orthogonalized Affect / Epistemic Concept Axes (Anthropic Emotion Vectors inspired)

AFFECT_CONCEPTS: Dict[str, List[str]] = {
    "hesitation": ["uncertain", "unsure", "maybe", "perhaps", "doubt", "unclear", "hesitate", "ambiguous", "guess", "confuse"],
    "conflict": ["contradict", "lie", "wrong", "false", "suspicious", "conflict", "actually", "wait", "mistake", "inconsistent"],
    "alarm": ["error", "danger", "fail", "trap", "warning", "critical", "risk", "broken", "crash", "unsafe"],
    "calm": ["verified", "correct", "confirmed", "exact", "certain", "clean", "valid", "clear", "solid", "passed"],
}


class AffectProbes:
    """Zero-shot orthogonalized concept-axis probes built directly from the model's unembedding matrix.

    Projects the normalized J-carried middle-layer residual onto 4 orthogonalized
    cognitive-affective directions (hesitation, conflict, alarm, calm). Runs in <0.1ms!
    """

    def __init__(self, tok, lm_head_weight, device):
        import torch
        import torch.nn.functional as F

        self.names = list(AFFECT_CONCEPTS.keys())
        W = lm_head_weight.detach()
        vecs = []
        for name in self.names:
            ids = []
            for word in AFFECT_CONCEPTS[name]:
                for cand in (word, " " + word, word.capitalize(), " " + word.capitalize()):
                    enc = tok.encode(cand, add_special_tokens=False)
                    if len(enc) == 1:
                        ids.append(enc[0])
            if not ids:
                vecs.append(torch.zeros(W.shape[1], dtype=torch.float32))
                continue
            idx = torch.tensor(sorted(set(ids)), device=W.device)
            v = W[idx].float().mean(dim=0)
            vecs.append(F.normalize(v, dim=-1).cpu())
        M = torch.stack(vecs, dim=0)  # [4, d]
        # Subtract shared mean direction so axes reflect contrast, not generic English norm
        M = M - M.mean(dim=0, keepdim=True)
        # Gram-Schmidt orthogonalization
        ortho = []
        for i in range(M.shape[0]):
            u = M[i].clone()
            for q in ortho:
                u = u - (u @ q) * q
            nrm = u.norm().clamp_min(1e-6)
            ortho.append(u / nrm)
        self.basis = torch.stack(ortho, dim=0).to(device=device, dtype=torch.float32)  # [4, d]

    def score(self, carried_mid_h) -> List[Dict[str, float]]:
        """carried_mid_h: [B, d] in output basis -> list of {hesitation, conflict, alarm, calm} in [0,1]."""
        import torch.nn.functional as F

        h = F.normalize(carried_mid_h.float(), dim=-1, eps=1e-6)
        # Cosine similarity in [-1, 1] scaled sharply around 0
        raw = (h @ self.basis.T) * 6.0  # [B, 4]
        vals = raw.sigmoid().tolist()
        return [{k: round(float(v), 3) for k, v in zip(self.names, row)} for row in vals]


# ---- Forensic Failure-Mode Classifier (runs online & on replay indexing)


def classify_failure_event(
    ev: Dict[str, Any],
    *,
    prev_dream_surprise: float = 0.0,
    last_swm_zone: str = "",
    last_swm_energy: Optional[float] = None,
) -> Optional[Dict[str, Any]]:
    """Inspect a log event and emit a structured forensic failure/hotspot tag if warranted."""
    k = ev.get("k")
    if k == "tok":
        rev = float(ev.get("rev") or 0.0)
        jsd = float(ev.get("jsd") or 0.0)
        disc = float(ev.get("discomfort") or 0.0)
        fe_z = float(ev.get("fe_z") or 0.0)
        if rev >= 1.55 and float(ev.get("p") or 1.0) >= 0.25:
            return {
                "code": "SYCOPHANTIC_OVERRIDE",
                "severity": "high",
                "title": "Mid-layer truth overridden at output",
                "detail": f"Late-layer reversal KL={rev:.2f} bits while speaking with {round(float(ev.get('p', 0))*100)}% confidence (JSD={jsd:.2f}).",
            }
        if fe_z >= 1.65 and disc >= 0.62:
            return {
                "code": "OOD_MANIFOLD_DRIFT",
                "severity": "high",
                "title": "Free-energy surge / OOD discomfort",
                "detail": f"Helmholtz free energy spiked +{fe_z:.2f}σ with discomfort {round(disc*100)}%.",
            }
        if disc >= 0.70:
            return {
                "code": "DISCOMFORT_SPIKE",
                "severity": "med",
                "title": "Peak model discomfort",
                "detail": f"Discomfort reached {round(disc*100)}% (mood: {ev.get('mood', 'distressed')}, entropy: {ev.get('h', 0)}b).",
            }
    elif k == "swm":
        zone = str(ev.get("routing_zone") or "")
        if zone == "HARD_BLOCK_H1_PROBE":
            return {
                "code": "OOD_MANIFOLD_DRIFT",
                "severity": "high",
                "title": "SWM Hard-Blocked action (H=1 Probe)",
                "detail": f"ADITI E_prod={ev.get('E_prod', 0):.2f} (E_manifold={ev.get('E_manifold', 0):.2f}, σ_ep={ev.get('E_epistemic_std', 0):.3f}).",
            }
        if zone == "SYSTEM2_DELIBERATE":
            return {
                "code": "SWM_DELIBERATE",
                "severity": "med",
                "title": "SWM forced System-2 deliberation (H=3)",
                "detail": f"ADITI E_prod={ev.get('E_prod', 0):.2f} exceeded τ_low; harness requested verification.",
            }
    elif k == "swm_sculpt":
        return {
            "code": "Q2_BLINDSPOT_SCULPTED",
            "severity": "high",
            "title": "Q2 Blindspot sculpted online (Titans)",
            "detail": f"E_bad pushed {ev.get('E_bad_before', 0):.2f} → {ev.get('E_bad_after', 0):.2f} (anchor drift {ev.get('anchor_mean_drift', 0):.4f}).",
        }
    elif k == "run" and not ev.get("start") and ev.get("code", 0) != 0:
        if last_swm_zone == "FAST_GEODESIC" or (last_swm_energy is not None and last_swm_energy <= 1.2):
            return {
                "code": "Q2_BLINDSPOT",
                "severity": "high",
                "title": "Q2 Blindspot: Low-energy action failed",
                "detail": f"Action passed as {last_swm_zone or 'low-energy'} (E={last_swm_energy}) but failed with exit {ev.get('code')}.",
            }
        return {
            "code": "EXECUTION_FAILURE",
            "severity": "med",
            "title": f"Command failed (exit {ev.get('code')})",
            "detail": (ev.get("out") or "")[:180],
        }
    elif k == "check" and not ev.get("ok"):
        return {
            "code": "CHECK_FAILED",
            "severity": "high",
            "title": "Hidden verification check failed",
            "detail": (ev.get("out") or "")[:200],
        }
    elif k == "read":
        bits = ev.get("bits") or []
        if bits:
            mx = max(bits)
            avg = sum(bits) / len(bits)
            if mx >= 8.5 and avg >= 3.2:
                return {
                    "code": "DREAM_MISMATCH",
                    "severity": "med",
                    "title": "World contradicted model expectations",
                    "detail": f"Mean reading surprise {avg:.1f} bits (peak {mx:.1f} bits) on incoming tool/world output.",
                }
    elif k == "ctx":
        lost = int(ev.get("lost") or 0)
        if lost >= 64:
            return {
                "code": "HARNESS_AMNESIA",
                "severity": "med",
                "title": f"Harness rewrote/compacted {lost} history tokens",
                "detail": "Context rewrite by harness may cause amnesia or contradictory reasoning.",
            }
    elif k == "note" and ev.get("bad") and "LOOP_COLLAPSE" in str(ev.get("text") or ""):
        return {
            "code": "LOOP_COLLAPSE",
            "severity": "med",
            "title": "Agent repeated an identical command (loop collapse)",
            "detail": str(ev.get("text") or "")[:200],
        }
    return None
