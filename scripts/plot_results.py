#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
Gera os gráficos e tabelas do artigo a partir de results/<cenário>/.

Saídas em results/figures/:
  fig1_port_throughput_<cen>.{png,pdf}  vazão por porta (Ryu) + referência iperf
  fig2_flow_throughput_<cen>.{png,pdf}  vazão por fluxo (5-tupla)
  fig3_port_pps_<cen>.{png,pdf}         taxa de pacotes por porta
  fig4_sampling_interval.{png,pdf}      efeito do intervalo de polling
  summary.md / summary.csv              validação Ryu x iperf e custo de controle

Uso:  python3 scripts/plot_results.py
"""
import csv
import json
import os
import re
import statistics as st
from collections import defaultdict

import matplotlib
matplotlib.use('Agg')
import matplotlib.pyplot as plt  # noqa: E402

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
RES = os.path.join(ROOT, 'results')
FIG = os.path.join(RES, 'figures')

# Paleta categórica (ordem fixa; cor segue a entidade, nunca a posição)
C_TCP, C_UDP, C_ICMP, C_4 = '#257de0', '#f47230', '#00b894', '#f2a600'
INK, INK2, GRID = '#191919', '#666666', '#e6e6e6'

# Janelas do cronograma (run_experiment.py)
PHASES = [(15, 45, 'TCP h1→h2'), (30, 60, 'UDP h3→h2 (10 Mbit/s)')]

plt.rcParams.update({
    'font.size': 9, 'axes.titlesize': 10, 'axes.labelsize': 9,
    'axes.edgecolor': INK2, 'axes.labelcolor': INK, 'xtick.color': INK2,
    'ytick.color': INK2, 'axes.grid': True, 'grid.color': GRID,
    'grid.linewidth': 0.6, 'axes.spines.top': False,
    'axes.spines.right': False, 'legend.frameon': False,
    'lines.linewidth': 2, 'savefig.dpi': 200, 'savefig.bbox': 'tight',
})


# ---------------------------------------------------------------- leitura
def read_csv(path):
    with open(path) as f:
        return list(csv.DictReader(f))


def meta(scen):
    d = {}
    with open(os.path.join(RES, scen, 'meta.txt')) as f:
        for line in f:
            k, v = line.strip().split('=', 1)
            d[k] = v
    return d


def fnum(x):
    return float(x) if x not in ('', None) else None


def port_series(scen, port, field):
    """[(t relativo a t0, valor)] para uma porta/campo."""
    t0 = float(meta(scen)['t0'])
    out = []
    for r in read_csv(os.path.join(RES, scen, 'port_stats.csv')):
        if r['port_no'] == str(port) and fnum(r[field]) is not None:
            out.append((float(r['ts']) - t0, float(r[field])))
    return out


def flow_series(scen):
    """{rótulo: [(t, kbps, pps)]} para fluxos IP (por 5-tupla)."""
    t0 = float(meta(scen)['t0'])
    series = defaultdict(list)
    for r in read_csv(os.path.join(RES, scen, 'flow_stats.csv')):
        if not r['ip_proto'] or fnum(r['kbps']) is None:
            continue
        proto = {'1': 'ICMP', '6': 'TCP', '17': 'UDP'}.get(r['ip_proto'], r['ip_proto'])
        label = '%s %s→%s' % (proto, _host(r['ipv4_src']), _host(r['ipv4_dst']))
        if proto == 'ICMP' and {r['ipv4_src'], r['ipv4_dst']} != {'10.0.0.1', '10.0.0.2'}:
            continue  # regras residuais do pingAll de aquecimento
        series[label].append((float(r['ts']) - t0, float(r['kbps']), float(r['pps'])))
    return series


def _host(ip):
    return 'h' + ip.split('.')[-1]


UNIT = {'K': 1e-3, 'M': 1.0, 'G': 1e3, '': 1e-6}


def iperf_series(path, start):
    """Lê relatórios -i 2 do iperf: [(t_fim, Mbit/s)] relativos a t0."""
    out = []
    if not os.path.exists(path):
        return out
    pat = re.compile(r'\]\s+([\d.]+)-\s*([\d.]+)\s+sec\s+[\d.]+\s+\w?Bytes\s+([\d.]+)\s+(\w?)bits/sec')
    for line in open(path):
        m = pat.search(line)
        if m:
            a, b, v, u = float(m.group(1)), float(m.group(2)), float(m.group(3)), m.group(4)
            if b - a <= 2.5:  # descarta o resumo final 0-30 s
                out.append((start + b, v * UNIT[u]))
    return out


# ---------------------------------------------------------------- figuras
def shade(ax, ymax_label=True):
    for (a, b, _), c in zip(PHASES, (C_TCP, C_UDP)):
        ax.axvspan(a, b, color=c, alpha=0.06, lw=0)
    ax.set_xlim(0, 90)
    ax.set_xlabel('tempo (s)')


def save(fig, name):
    os.makedirs(FIG, exist_ok=True)
    for ext in ('png', 'pdf'):
        fig.savefig(os.path.join(FIG, '%s.%s' % (name, ext)))
    plt.close(fig)


def steps(ax, data, **kw):
    if not data:
        return
    xs, ys = zip(*data)
    ax.plot(xs, ys, drawstyle='steps-pre', **kw)


def fig_port_throughput(scen):
    """Vazão por porta medida pelo Ryu + pontos do iperf (receptor)."""
    m = meta(scen)
    fig, ax = plt.subplots(figsize=(6.4, 3.0))
    shade(ax)
    p1 = [(t, v / 1e3) for t, v in port_series(scen, 1, 'rx_kbps')]
    p3 = [(t, v / 1e3) for t, v in port_series(scen, 3, 'rx_kbps')]
    p2 = [(t, v / 1e3) for t, v in port_series(scen, 2, 'tx_kbps')]
    steps(ax, p1, color=C_TCP, label='s1-eth1 RX (h1, TCP)')
    steps(ax, p3, color=C_UDP, label='s1-eth3 RX (h3, UDP)')
    steps(ax, p2, color=INK, lw=1.2, ls=(0, (4, 2)), zorder=5,
          label='s1-eth2 TX (→h2, total)')
    it = iperf_series(os.path.join(RES, scen, 'iperf_tcp_server.txt'), 15)
    iu = iperf_series(os.path.join(RES, scen, 'iperf_udp_server.txt'), 30)
    if it:
        ax.plot(*zip(*it), 'o', ms=4, mfc='white', mec=C_TCP, mew=1.2,
                label='iperf TCP (receptor, -i 2)')
    if iu:
        ax.plot(*zip(*iu), 's', ms=4, mfc='white', mec=C_UDP, mew=1.2,
                label='iperf UDP (receptor, -i 2)')
    bw = float(m['bw_mbps'])
    if bw > 0:
        ax.axhline(bw, color=INK2, ls='--', lw=1)
        ax.text(89, bw, 'capacidade %g Mbit/s' % bw, ha='right', va='bottom',
                color=INK2, fontsize=8)
        ax.set_ylim(0, bw * 1.35)
    else:
        ax.set_yscale('symlog', linthresh=1)
    ax.set_ylabel('vazão (Mbit/s)')
    ax.set_title('Vazão por porta — %s (polling %s s)' % (_scen_title(m), m['interval_s']),
                 loc='left')
    ax.legend(ncol=3, fontsize=7, loc='upper left', bbox_to_anchor=(0, -0.2))
    save(fig, 'fig1_port_throughput_%s' % scen.split('/')[0])


def fig_flow_throughput(scen):
    m = meta(scen)
    fs = flow_series(scen)
    fig, axes = plt.subplots(1, 2, figsize=(6.4, 2.8))
    colors = {'TCP': C_TCP, 'UDP': C_UDP, 'ICMP': C_ICMP}
    for label in sorted(fs):
        proto = label.split()[0]
        style = '-' if '→h2' in label else ':'
        c = colors.get(proto, C_4)
        steps(axes[0], [(t, k / 1e3) for t, k, _ in fs[label]], color=c, ls=style, label=label)
        steps(axes[1], [(t, p) for t, _, p in fs[label]], color=c, ls=style, label=label)
    for ax in axes:
        shade(ax)
    if float(m['bw_mbps']) <= 0:
        axes[0].set_yscale('symlog', linthresh=1)
    axes[1].set_yscale('symlog', linthresh=1)
    axes[0].set_ylabel('vazão (Mbit/s)')
    axes[1].set_ylabel('pacotes/s')
    axes[0].set_title('Vazão por fluxo (OFPFlowStats)', loc='left')
    axes[1].set_title('Taxa de pacotes por fluxo', loc='left')
    h, l = axes[0].get_legend_handles_labels()
    fig.suptitle('%s — polling %s s (tracejado: sentido de retorno)'
                 % (_scen_title(m), m['interval_s']), x=0.01, ha='left',
                 fontsize=8.5, color=INK2)
    fig.tight_layout(rect=(0, 0.12, 1, 0.95))
    fig.legend(h, l, ncol=3, fontsize=7.5, loc='lower center', bbox_to_anchor=(0.5, 0.0))
    save(fig, 'fig2_flow_throughput_%s' % scen.split('/')[0])


def fig_port_pps(scen):
    m = meta(scen)
    fig, ax = plt.subplots(figsize=(6.4, 2.6))
    shade(ax)
    steps(ax, port_series(scen, 2, 'tx_pps'), color=INK, lw=1.4, label='s1-eth2 TX (→h2)')
    steps(ax, port_series(scen, 1, 'rx_pps'), color=C_TCP, label='s1-eth1 RX (h1)')
    steps(ax, port_series(scen, 3, 'rx_pps'), color=C_UDP, label='s1-eth3 RX (h3)')
    ax.set_yscale('symlog', linthresh=1)
    ax.set_ylabel('pacotes/s')
    ax.set_title('Taxa de pacotes por porta — %s' % _scen_title(m), loc='left')
    ax.legend(ncol=3, fontsize=7.5, loc='upper left', bbox_to_anchor=(0, -0.22))
    save(fig, 'fig3_port_pps_%s' % scen.split('/')[0])


def fig_sampling():
    scens = [s + '/r1' for s in ('bw20_i1', 'bw20_i2', 'bw20_i5', 'bw20_i10')
             if os.path.exists(os.path.join(RES, s, 'r1', 'meta.txt'))]
    if not scens:
        return
    fig, ax = plt.subplots(figsize=(6.4, 2.8))
    shade(ax)
    for s, c in zip(scens, (C_ICMP, C_TCP, C_UDP, INK)):
        steps(ax, [(t, v / 1e3) for t, v in port_series(s, 2, 'tx_kbps')],
              color=c, lw=1.6, label='polling %s s' % meta(s)['interval_s'].rstrip('0').rstrip('.'))
    ax.axhline(20, color=INK2, ls='--', lw=1)
    ax.set_ylim(0, 27)
    ax.set_ylabel('vazão s1-eth2 TX (Mbit/s)')
    ax.set_title('Efeito do intervalo de polling sobre a série observada (enlace 20 Mbit/s)',
                 loc='left')
    ax.legend(ncol=4, fontsize=7.5, loc='upper left', bbox_to_anchor=(0, -0.22))
    save(fig, 'fig4_sampling_interval')


def _scen_title(m):
    bw = float(m['bw_mbps'])
    return 'enlaces de %g Mbit/s' % bw if bw > 0 else 'enlaces sem limite'


# ---------------------------------------------------------------- tabelas
T95 = {1: 12.706, 2: 4.303, 3: 3.182, 4: 2.776, 5: 2.571, 6: 2.447, 7: 2.365,
       8: 2.306, 9: 2.262, 10: 2.228}


def ci95(vals):
    """(média, semiamplitude do IC95% pela distribuição t de Student)."""
    vals = [v for v in vals if v == v]  # remove NaN
    if not vals:
        return float('nan'), float('nan')
    if len(vals) == 1:
        return vals[0], float('nan')
    return st.mean(vals), T95.get(len(vals) - 1, 1.96) * st.stdev(vals) / len(vals) ** 0.5


def reps(scen):
    d = os.path.join(RES, scen)
    if not os.path.isdir(d):
        return []
    return sorted(r for r in os.listdir(d)
                  if r.startswith('r') and os.path.exists(os.path.join(d, r, 'meta.txt')))


def window_mean(series, a, b):
    vals = [v for t, v in series if a < t <= b]
    return st.mean(vals) if vals else float('nan')


def run_metrics(run):
    """Métricas de uma execução (run = 'cenario/rN')."""
    m = meta(run)
    ctrl = read_csv(os.path.join(RES, run, 'control_overhead.csv'))
    dur = float(ctrl[-1]['ts']) - float(ctrl[0]['ts']) if len(ctrl) > 1 else float('nan')
    tot = sum(int(r['request_bytes']) + int(r['reply_bytes']) for r in ctrl)
    rtts = sorted(float(r['rtt_ms']) for r in ctrl if r['rtt_ms'])
    flow_rtts = sorted(float(r['rtt_ms']) for r in ctrl if r['rtt_ms'] and r['kind'] == 'flow')
    flow_rep = [int(r['reply_bytes']) for r in ctrl if r['kind'] == 'flow']
    flow_ent = [int(r['entries']) for r in ctrl if r['kind'] == 'flow']
    n_sw = int(m.get('n_switches', 1) or 1)
    out = {
        'ctrl_bytes_s': tot / dur if dur else float('nan'),
        'rtt_med_ms': st.median(rtts) if rtts else float('nan'),
        'rtt_p95_ms': rtts[int(0.95 * (len(rtts) - 1))] if rtts else float('nan'),
        'flow_rtt_p95_ms': flow_rtts[int(0.95 * (len(flow_rtts) - 1))] if flow_rtts else float('nan'),
        'flow_reply_bytes': st.mean(flow_rep) if flow_rep else float('nan'),
        'flow_entries_per_poll': (sum(flow_ent) / (len(flow_ent) / n_sw)) if flow_ent else float('nan'),
        'cpu_pct': (100 * float(m['ryu_cpu_s']) / float(m['ryu_wall_s'])
                    if m.get('ryu_cpu_s') not in (None, '', 'nan') else float('nan')),
        'n_switches': n_sw, 'n_hosts': int(m.get('n_hosts', 3) or 3),
    }
    if m.get('topo', 'single') == 'single':
        p1 = [(t, v / 1e3) for t, v in port_series(run, 1, 'rx_kbps')]
        p2 = [(t, v / 1e3) for t, v in port_series(run, 2, 'tx_kbps')]
        p3 = [(t, v / 1e3) for t, v in port_series(run, 3, 'rx_kbps')]
        ipf = iperf_series(os.path.join(RES, run, 'iperf_tcp_server.txt'), 15)
        tr, ti = window_mean(p1, 17, 29), window_mean(ipf, 17, 29)
        out.update({
            'tcp_ryu_mbps': tr, 'tcp_iperf_mbps': ti,
            'err_pct': (tr - ti) / ti * 100 if ti else float('nan'),
            'mix_tcp_mbps': window_mean(p1, 33, 45),
            'mix_udp_mbps': window_mean(p3, 33, 45),
            'mix_out_mbps': window_mean(p2, 33, 45),
        })
    bj = os.path.join(FIG, 'bridge', 'bridge_%s_%s.json' % tuple(run.split('/')))
    if os.path.exists(bj):
        b = json.load(open(bj))
        out['detect_delay_s'] = b.get('detect_delay_s') if b.get('detect_delay_s') is not None else float('nan')
        out['reopt_events'] = b['reopt_event_count']
        out['reopt_periodic'] = b['reopt_periodic_count']
        out['mae_naive'] = b['predictor_mae_mbps']['naive']
        out['mae_ar3'] = b['predictor_mae_mbps'].get('ar3', float('nan'))
    return out


def aggregate(scen):
    runs = [run_metrics('%s/%s' % (scen, r)) for r in reps(scen)]
    keys = sorted({k for r in runs for k in r})
    return len(runs), {k: ci95([r[k] for r in runs if k in r]) for k in keys}


def fmt(mc, nd=2):
    m, c = mc
    if m != m:
        return '–'
    return ('%.*f' % (nd, m)) + ('' if c != c else (' ± %.*f' % (nd, c)))


def summary():
    os.makedirs(FIG, exist_ok=True)
    scens = ['unlimited_i2', 'bw20_i1', 'bw20_i2', 'bw20_i5', 'bw20_i10']
    cols = [('tcp_ryu_mbps', 'TCP Ryu (Mbit/s)', 2), ('tcp_iperf_mbps', 'TCP iperf (Mbit/s)', 2),
            ('err_pct', 'Erro (%)', 2), ('mix_tcp_mbps', 'Disputa TCP', 2),
            ('mix_udp_mbps', 'Disputa UDP', 2), ('mix_out_mbps', 'Saída h2', 2),
            ('ctrl_bytes_s', 'Controle (B/s)', 0), ('rtt_med_ms', 'RTT med (ms)', 1),
            ('cpu_pct', 'CPU Ryu (%)', 2), ('detect_delay_s', 'Atraso detecção (s)', 1),
            ('reopt_events', 'Eventos', 1), ('reopt_periodic', 'Periódico', 0),
            ('mae_naive', 'MAE ingênuo', 2), ('mae_ar3', 'MAE AR(3)', 2)]
    rows, raw = [], []
    for s in scens:
        n, agg = aggregate(s)
        if not n:
            continue
        rows.append('| %s | %d | ' % (s, n) + ' | '.join(fmt(agg.get(k, (float('nan'),) * 2), nd)
                                                         for k, _, nd in cols) + ' |')
        raw.append(dict(cenario=s, n=n, **{k: agg[k][0] for k, _, _ in cols if k in agg},
                        **{k + '_ci95': agg[k][1] for k, _, _ in cols if k in agg}))
    with open(os.path.join(FIG, 'summary.md'), 'w') as f:
        f.write('Média ± IC95% (t de Student) sobre n repetições\n\n')
        f.write('| Cenário | n | ' + ' | '.join(c for _, c, _ in cols) + ' |\n')
        f.write('|' + '---|' * (len(cols) + 2) + '\n' + '\n'.join(rows) + '\n')
    _write_csv(os.path.join(FIG, 'summary.csv'), raw)

    # Escalabilidade (árvores)
    scols = [('n_switches', 'Switches', 0), ('n_hosts', 'Hosts', 0),
             ('flow_entries_per_poll', 'Regras/consulta', 1),
             ('flow_reply_bytes', 'Bytes FlowStatsReply/switch', 0),
             ('ctrl_bytes_s', 'Controle (B/s)', 0), ('rtt_med_ms', 'RTT med (ms)', 1),
             ('flow_rtt_p95_ms', 'RTT p95 FlowStats (ms)', 1), ('cpu_pct', 'CPU Ryu (%)', 2)]
    rows, raw = [], []
    for s in ('tree_d1', 'tree_d2', 'tree_d3'):
        n, agg = aggregate(s)
        if not n:
            continue
        rows.append('| %s | %d | ' % (s, n) + ' | '.join(fmt(agg[k], nd) for k, _, nd in scols) + ' |')
        raw.append(dict(cenario=s, n=n, **{k: agg[k][0] for k, _, _ in scols},
                        **{k + '_ci95': agg[k][1] for k, _, _ in scols}))
    if rows:
        with open(os.path.join(FIG, 'scaling.md'), 'w') as f:
            f.write('Árvore fanout 3, enlaces 20 Mbit/s, polling 2 s. Média ± IC95%\n\n')
            f.write('| Cenário | n | ' + ' | '.join(c for _, c, _ in scols) + ' |\n')
            f.write('|' + '---|' * (len(scols) + 2) + '\n' + '\n'.join(rows) + '\n')
        _write_csv(os.path.join(FIG, 'scaling.csv'), raw)
        fig_scaling(raw)
    fig_tradeoff()
    for fn in ('summary.md', 'scaling.md'):
        if os.path.exists(os.path.join(FIG, fn)):
            print(open(os.path.join(FIG, fn)).read())


def _write_csv(path, rows):
    if not rows:
        return
    keys = []
    for r in rows:
        keys += [k for k in r if k not in keys]
    with open(path, 'w', newline='') as f:
        w = csv.DictWriter(f, keys, restval='')
        w.writeheader()
        w.writerows(rows)


def fig_scaling(raw):
    """Custo do monitoramento vs. número de switches (small multiples)."""
    x = [r['n_switches'] for r in raw]
    panels = [('ctrl_bytes_s', 'canal de controle (kB/s)', 1e-3),
              ('flow_rtt_p95_ms', 'RTT p95 FlowStats (ms)', 1),
              ('cpu_pct', 'CPU do Ryu (%)', 1)]
    fig, axes = plt.subplots(1, 3, figsize=(6.4, 2.2))
    for ax, (k, lab, sc) in zip(axes, panels):
        y = [r[k] * sc for r in raw]
        e = [(r[k + '_ci95'] if r[k + '_ci95'] == r[k + '_ci95'] else 0) * sc for r in raw]
        ax.errorbar(x, y, yerr=e, color=C_TCP, marker='o', ms=5, capsize=3, lw=2)
        for xi, yi in zip(x, y):
            ax.annotate('%.1f' % yi, (xi, yi), textcoords='offset points', xytext=(0, 6),
                        ha='center', fontsize=7, color=INK)
        ax.set_xticks(x)
        ax.set_xlabel('switches')
        ax.set_title(lab, loc='left', fontsize=8.5)
        ax.set_ylim(0, max(y) * 1.3)
    fig.tight_layout()
    save(fig, 'fig6_scaling')


def fig_tradeoff():
    """Atraso de detecção vs. custo de controle por intervalo de polling."""
    pts = []
    for i in (1, 2, 5, 10):
        n, agg = aggregate('bw20_i%d' % i)
        if n and 'detect_delay_s' in agg:
            pts.append((i, agg['ctrl_bytes_s'], agg['detect_delay_s']))
    if not pts:
        return
    fig, ax = plt.subplots(figsize=(3.2, 2.4))
    for i, (cx, ce), (dy, de) in pts:
        ax.errorbar(cx, dy, xerr=ce if ce == ce else 0, yerr=de if de == de else 0,
                    color=C_TCP, marker='o', ms=5, capsize=3)
        ax.annotate('T=%d s' % i, (cx, dy), textcoords='offset points', xytext=(6, 4),
                    fontsize=7.5, color=INK)
    ax.set_xlabel('custo no canal de controle (B/s)')
    ax.set_ylabel('atraso de detecção (s)')
    ax.set_title('Compromisso do intervalo de polling', loc='left', fontsize=8.5)
    ax.set_xlim(0, max(p[1][0] for p in pts) * 1.25)
    ax.set_ylim(0, max(p[2][0] for p in pts) * 1.35)
    save(fig, 'fig7_tradeoff')


def main():
    for scen in ('unlimited_i2', 'bw20_i2', 'bw20_i10'):
        if os.path.exists(os.path.join(RES, scen, 'r1', 'meta.txt')):
            run = scen + '/r1'
            fig_port_throughput(run)
            fig_flow_throughput(run)
            fig_port_pps(run)
    fig_sampling()
    summary()
    print('Figuras em', FIG)


if __name__ == '__main__':
    main()
