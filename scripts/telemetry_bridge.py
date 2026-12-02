#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
telemetry_bridge.py — ponte entre o Traffic Monitor (Ryu) e um otimizador
GA + ML de alocação de VNFs/SFC (Trilha A).

Transforma a telemetria OpenFlow em três artefatos consumidos pelo otimizador:

  1. Estado do substrato (por enlace): capacidade, carga, utilização,
     capacidade residual, flag de ociosidade e potência estimada por um
     modelo linear parametrizável  P(u) = P_idle + (P_max - P_idle) * u.
     -> restrições de banda e termo energético da função de aptidão do GA.
  2. Vetor de features por enlace (lags, EWMA, Δ) e previsão um passo à frente
     da carga (ingênuo, EWMA, AR(p) por mínimos quadrados).
     -> camada preditiva que orienta a inicialização/aptidão do GA.
  3. Gatilho de re-otimização: dispara quando a utilização prevista excede
     um limiar (padrão 0,8), em vez de reotimizar periodicamente.

Modos:
  offline:  python3 scripts/telemetry_bridge.py --scenario bw20_i1 --capacity 20
  online:   python3 scripts/telemetry_bridge.py --rest http://127.0.0.1:8080 --capacity 20

Saídas (offline) em results/figures/: bridge_<cen>.json, bridge_<cen>.md,
fig5_bridge_<cen>.{png,pdf}.

Os parâmetros de potência são ILUSTRATIVOS (valores relativos); a dissertação
deve calibrá-los com o modelo energético do simulador utilizado.
"""
import argparse
import csv
import json
import os
import time
import urllib.request
from collections import defaultdict

import numpy as np

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
RES = os.path.join(ROOT, 'results')
FIG = os.path.join(RES, 'figures')


# ------------------------------------------------------------------ modelo
class LinkState:
    """Série temporal de carga (Mbit/s) de um enlace switch-porta."""

    def __init__(self, key, capacity, p_idle, p_max, idle_thr=0.01, idle_win=3):
        self.key, self.cap = key, capacity
        self.p_idle, self.p_max = p_idle, p_max
        self.idle_thr, self.idle_win = idle_thr, idle_win
        self.t, self.load = [], []

    def add(self, t, rx_mbps, tx_mbps):
        # Carga do enlace full-duplex = maior dos dois sentidos
        self.t.append(t)
        self.load.append(max(rx_mbps, tx_mbps))

    # --- estado para as restrições / energia do GA
    def state(self):
        u = self.load[-1] / self.cap if self.cap else 0.0
        recent = self.load[-self.idle_win:]
        idle = len(recent) == self.idle_win and all(x / self.cap < self.idle_thr for x in recent)
        return {
            'link': self.key, 'capacity_mbps': self.cap,
            'load_mbps': round(self.load[-1], 3), 'utilization': round(u, 4),
            'residual_mbps': round(max(self.cap - self.load[-1], 0.0), 3),
            'idle': idle,
            'power_w': round(self.p_idle + (self.p_max - self.p_idle) * min(u, 1.0), 3),
        }

    # --- features para o preditor
    def features(self, lags=3, alpha=0.5):
        x = self.load
        if len(x) < lags + 1:
            return None
        ew = ewma(x, alpha)
        return {'lags': [round(v, 3) for v in x[-lags:]], 'ewma': round(ew[-1], 3),
                'delta': round(x[-1] - x[-2], 3)}


def event_triggers(ts, load, cap, thr, delta):
    """[(t, motivo)] para cruzamentos do limiar ou saltos de utilização."""
    ev = []
    for i in range(1, len(load)):
        u0, u1 = load[i - 1] / cap, load[i] / cap
        if (u0 <= thr) != (u1 <= thr):
            ev.append((round(ts[i], 1), 'limiar ' + ('↑' if u1 > thr else '↓')))
        elif abs(u1 - u0) > delta:
            ev.append((round(ts[i], 1), 'Δu=%+.2f' % (u1 - u0)))
    return ev


def ewma(x, alpha):
    out, s = [], x[0]
    for v in x:
        s = alpha * v + (1 - alpha) * s
        out.append(s)
    return out


def fit_ar(x, p):
    """AR(p) com intercepto por mínimos quadrados: x_t = c + Σ a_i x_{t-i}."""
    X = np.array([[1.0] + list(x[i - p:i][::-1]) for i in range(p, len(x))])
    y = np.array(x[p:])
    coef, *_ = np.linalg.lstsq(X, y, rcond=None)
    return coef


def predict_ar(coef, hist):
    p = len(coef) - 1
    return float(coef[0] + np.dot(coef[1:], hist[-p:][::-1]))


def evaluate_predictors(series, p=3, alpha=0.5, train_frac=0.5):
    """Previsão um passo à frente; treina AR na 1ª metade, avalia na 2ª."""
    x = list(series)
    n_tr = int(len(x) * train_frac)
    coef = fit_ar(x[:n_tr], p)
    ew = ewma(x, alpha)
    res = {'naive': [], 'ewma': [], 'ar%d' % p: []}
    preds = {'naive': [None] * len(x), 'ewma': [None] * len(x), 'ar%d' % p: [None] * len(x)}
    for i in range(max(n_tr, p), len(x)):
        pn, pe, pa = x[i - 1], ew[i - 1], predict_ar(coef, x[:i])
        for k, v in (('naive', pn), ('ewma', pe), ('ar%d' % p, pa)):
            res[k].append(abs(v - x[i]))
            preds[k][i] = v
    mae = {k: float(np.mean(v)) for k, v in res.items()}
    return mae, preds, n_tr, coef


# ------------------------------------------------------------------ entrada
def load_offline(run_dir, capacity, p_idle, p_max, dpid='1'):
    t0 = float(dict(l.strip().split('=', 1) for l in open(os.path.join(run_dir, 'meta.txt')))['t0'])
    links = {}
    with open(os.path.join(run_dir, 'port_stats.csv')) as f:
        for r in csv.DictReader(f):
            if r['dpid'] != dpid or r['port_no'] == 'LOCAL' or not r['rx_kbps']:
                continue
            key = 's%s-eth%s' % (r['dpid'], r['port_no'])
            ls = links.setdefault(key, LinkState(key, capacity, p_idle, p_max))
            ls.add(float(r['ts']) - t0, float(r['rx_kbps']) / 1e3, float(r['tx_kbps']) / 1e3)
    flows = defaultdict(list)
    with open(os.path.join(run_dir, 'flow_stats.csv')) as f:
        for r in csv.DictReader(f):
            if r['ip_proto'] in ('6', '17') and r['kbps']:
                flows[(r['ipv4_src'], r['ipv4_dst'], r['ip_proto'])].append(
                    (float(r['ts']) - t0, float(r['kbps']) / 1e3))
    return links, flows


def run_online(base, capacity, p_idle, p_max, thr, period):
    """Consome a API northbound do Ryu e imprime estado + gatilhos."""
    links = {}
    while True:
        ports = json.load(urllib.request.urlopen(base + '/monitor/ports'))
        for k, p in ports.items():
            if p['port_no'] == 'LOCAL' or p['rx_kbps'] is None:
                continue
            key = 's%s-eth%s' % (p['dpid'], p['port_no'])
            ls = links.setdefault(key, LinkState(key, capacity, p_idle, p_max))
            if not ls.t or ls.t[-1] != p['ts']:
                ls.add(p['ts'], p['rx_kbps'] / 1e3, p['tx_kbps'] / 1e3)
        for ls in links.values():
            st = ls.state()
            f = ls.features()
            pred = (0.5 * ls.load[-1] + 0.5 * ewma(ls.load, 0.5)[-1]) if f else ls.load[-1]
            flag = '  >>> GATILHO re-otimização' if pred / capacity > thr else ''
            print('%s u=%.2f resid=%.1f Mbit/s idle=%s P=%.1fW prev=%.1f%s' % (
                st['link'], st['utilization'], st['residual_mbps'], st['idle'],
                st['power_w'], pred, flag))
        print('-' * 60)
        time.sleep(period)


# ------------------------------------------------------------------ offline
def offline(args):
    run_dir = os.path.join(RES, args.scenario, 'r%d' % args.rep)
    links, flows = load_offline(run_dir, args.capacity, args.p_idle, args.p_max)
    target = links['s1-eth2']  # enlace de gargalo (destino h2)
    mae, preds, n_tr, coef = evaluate_predictors(target.load, p=args.order)

    # Gatilho orientado a eventos: re-otimiza quando a utilização cruza o
    # limiar (subindo ou descendo) ou varia mais que --delta entre consultas.
    # Comparado à re-otimização periódica (uma execução do GA por consulta).
    key_ar = 'ar%d' % args.order
    triggers = event_triggers(target.t, target.load, args.capacity, args.threshold, args.delta)
    sat = [round(t, 1) for t, v in zip(target.t, target.load) if v / args.capacity > args.threshold]

    # Energia: potência total por amostra (soma dos 3 enlaces), comparada a
    # um baseline "sempre ligado a plena carga" e ao desligamento dos ociosos
    keys = sorted(links)
    n = min(len(links[k].load) for k in keys)
    p_total, p_sleep = [], []
    for i in range(n):
        tot = slp = 0.0
        for k in keys:
            u = min(links[k].load[i] / args.capacity, 1.0)
            pw = args.p_idle + (args.p_max - args.p_idle) * u
            tot += pw
            slp += 0.0 if u < 0.01 else pw
        p_total.append(tot)
        p_sleep.append(slp)

    # Snapshot de entrada do GA no instante de maior carga
    i_peak = int(np.argmax(target.load))
    snap_links = []
    for k in keys:
        ls = links[k]
        sub = LinkState(k, ls.cap, ls.p_idle, ls.p_max)
        for t, v in zip(ls.t[:i_peak + 1], ls.load[:i_peak + 1]):
            sub.t.append(t)
            sub.load.append(v)
        d = sub.state()
        d['features'] = sub.features()
        snap_links.append(d)
    t_peak = target.t[i_peak]
    demands = []
    for (src, dst, proto), ser in flows.items():
        near = [v for t, v in ser if abs(t - t_peak) <= 2 * args.interval_hint]
        if near:
            demands.append({'src': src, 'dst': dst, 'proto': {'6': 'TCP', '17': 'UDP'}[proto],
                            'demand_mbps': round(float(np.mean(near)), 3)})
    snapshot = {
        'scenario': args.scenario, 'rep': args.rep, 't': round(t_peak, 2),
        'links': snap_links, 'flow_demands': demands,
        'predictor_mae_mbps': {k: round(v, 3) for k, v in mae.items()},
        'ar_coefficients': [round(float(c), 4) for c in coef],
        'reopt_trigger_threshold': args.threshold,
        'reopt_events': triggers,
        'reopt_event_count': len(triggers),
        # atraso entre o início do TCP (t=15 s) e o 1º evento de subida
        'detect_delay_s': next((round(t - 15.0, 2) for t, why in triggers
                                if t >= 15.0 and ('↑' in why or '+' in why)), None),
        'reopt_periodic_count': len(target.t),
        'first_saturation_t': sat[0] if sat else None,
        'energy_relative': {
            'mean_power_all_on': round(float(np.mean(p_total)), 3),
            'mean_power_sleep_idle': round(float(np.mean(p_sleep)), 3),
            'saving_pct': round(100 * (1 - np.mean(p_sleep) / np.mean(p_total)), 2),
        },
    }
    os.makedirs(FIG, exist_ok=True)
    os.makedirs(os.path.join(FIG, 'bridge'), exist_ok=True)
    with open(os.path.join(FIG, 'bridge', 'bridge_%s_r%d.json' % (args.scenario, args.rep)), 'w') as f:
        json.dump(snapshot, f, indent=2, ensure_ascii=False)
    if not args.quiet:
        print(json.dumps(snapshot, indent=2, ensure_ascii=False))
    if args.rep == 1:
        plot(args, target, preds, n_tr, key_ar)


def plot(args, target, preds, n_tr, key_ar):
    import matplotlib
    matplotlib.use('Agg')
    import matplotlib.pyplot as plt
    plt.rcParams.update({'font.size': 9, 'axes.spines.top': False, 'axes.spines.right': False,
                         'axes.grid': True, 'grid.color': '#e6e6e6', 'legend.frameon': False,
                         'savefig.dpi': 200, 'savefig.bbox': 'tight'})
    fig, ax = plt.subplots(figsize=(6.4, 2.8))
    t = target.t
    u = [v / args.capacity for v in target.load]
    ax.axvspan(t[0], t[n_tr], color='#666666', alpha=0.07, lw=0)
    ax.text(t[1], 1.12, 'treino AR(%d)' % args.order, fontsize=7.5, color='#666666')
    ax.plot(t, u, drawstyle='steps-pre', color='#191919', lw=1.4, label='utilização medida (s1-eth2)')
    for k, c, ls in (('naive', '#00b894', ':'), ('ewma', '#f47230', '--'), (key_ar, '#257de0', '-')):
        pts = [(ti, p / args.capacity) for ti, p in zip(t, preds[k]) if p is not None]
        if pts:
            ax.plot(*zip(*pts), color=c, ls=ls, lw=1.6, label='previsão %s' % k)
    ax.axhline(args.threshold, color='#ec4647', lw=1, ls='--')
    ax.text(t[-1], args.threshold + 0.02, 'limiar de re-otimização', ha='right', fontsize=7.5,
            color='#666666')
    for i, (te, why) in enumerate(event_triggers(t, target.load, args.capacity,
                                                  args.threshold, args.delta)):
        ax.axvline(te, color='#6a4ce2', lw=0.9, ls=':', label='evento de re-otimização' if i == 0 else None)
    ax.set_ylim(0, 1.2)
    ax.set_xlim(0, 90)
    ax.set_xlabel('tempo (s)')
    ax.set_ylabel('utilização do enlace')
    ax.set_title('Telemetria → preditor → gatilho do GA (%s)' % args.scenario, loc='left')
    ax.legend(ncol=3, fontsize=7, loc='upper left', bbox_to_anchor=(0, -0.2))
    for ext in ('png', 'pdf'):
        fig.savefig(os.path.join(FIG, 'fig5_bridge_%s.%s' % (args.scenario, ext)))


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument('--scenario', default='bw20_i1')
    ap.add_argument('--rep', type=int, default=1)
    ap.add_argument('--quiet', action='store_true')
    ap.add_argument('--rest', help='URL base da API do monitor (modo online)')
    ap.add_argument('--capacity', type=float, default=20.0, help='capacidade dos enlaces (Mbit/s)')
    ap.add_argument('--p-idle', type=float, default=1.0, help='potência relativa da porta ociosa')
    ap.add_argument('--p-max', type=float, default=2.0, help='potência relativa da porta a 100%%')
    ap.add_argument('--threshold', type=float, default=0.8)
    ap.add_argument('--order', type=int, default=3)
    ap.add_argument('--delta', type=float, default=0.25, help='salto de utilização que dispara evento')
    ap.add_argument('--interval-hint', type=float, default=1.0)
    ap.add_argument('--period', type=float, default=2.0)
    args = ap.parse_args()
    if args.rest:
        run_online(args.rest.rstrip('/'), args.capacity, args.p_idle, args.p_max,
                   args.threshold, args.period)
    else:
        offline(args)


if __name__ == '__main__':
    main()
