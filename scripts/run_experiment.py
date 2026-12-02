#!/usr/bin/env python2
# -*- coding: utf-8 -*-
"""
Executa um cenário experimental completo e reprodutível:

  1. sobe o Ryu com monitor_traffic.py (porta 6653, intervalo configurável);
  2. cria a topologia no Mininet com OVS em OpenFlow 1.3:
       --topo single  ->  single,3 (enunciado)
       --topo tree    ->  tree,depth=D,fanout=F (estudo de escalabilidade)
     opcionalmente com enlaces limitados via TCLink/HTB (--bw);
  3. gera tráfego heterogêneo segundo um cronograma fixo:

        t =  0 s  início (rede ociosa)
        t =  5 s  CLI ping SRV (ICMP, 1 pkt/s até o fim)
        t = 15 s  CLI -> SRV  iperf TCP  por 30 s  (-i 2)
        t = 30 s  UDP -> SRV  iperf UDP 10 Mbit/s por 30 s (-i 2)
        t = 90 s  fim

     single: CLI=h1, SRV=h2, UDP=h3 (exatamente o enunciado).
     tree:   CLI=h1, SRV=último host, UDP=host do meio — os caminhos
             atravessam a raiz da árvore;
  4. salva CSVs do monitor, log do Ryu, saídas do iperf/ping, tabela de
     fluxos do OVS, events.csv e meta.txt (inclui tempo de CPU do Ryu).

Resultados em results/<name>/r<rep>/.

Compatível com Python 2 (Mininet do Ubuntu 20.04) e Python 3.

Uso (dentro do container, como root):
    python2 scripts/run_experiment.py --name bw20_i2 --bw 20 --interval 2 --rep 1
    python2 scripts/run_experiment.py --name tree_d2 --topo tree --depth 2 --fanout 3 --bw 20 --interval 2
"""
from __future__ import print_function

import argparse
import csv
import os
import socket
import subprocess
import sys
import time
from functools import partial

# mininet.net precisa ser importado antes de mininet.link (import circular
# no Mininet 2.2.2 empacotado pelo Ubuntu 20.04)
from mininet.net import Mininet
from mininet.link import TCLink
from mininet.log import setLogLevel
from mininet.node import OVSSwitch, RemoteController
from mininet.topo import SingleSwitchTopo
from mininet.topolib import TreeTopo

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
END_T = 90


def schedule(cli, srv, udp, srv_ip):
    """(instante relativo, host, descrição, comando, arquivo de saída)"""
    return [
        (5,  cli, 'ping %s->%s' % (cli, srv), 'ping -i 1 -c 84 %s' % srv_ip, 'ping.txt'),
        (15, cli, 'iperf TCP %s->%s 30s' % (cli, srv),
         'iperf -c %s -t 30 -i 2' % srv_ip, 'iperf_tcp_client.txt'),
        (30, udp, 'iperf UDP %s->%s 10M' % (udp, srv),
         'iperf -c %s -u -b 10M -t 30 -i 2' % srv_ip, 'iperf_udp_client.txt'),
    ]


def wait_port(port, timeout=20):
    t = time.time()
    while time.time() - t < timeout:
        s = socket.socket()
        try:
            s.connect(('127.0.0.1', port))
            return True
        except socket.error:
            time.sleep(0.3)
        finally:
            s.close()
    return False


def cpu_seconds(pid):
    """Tempo de CPU (user+system) consumido por um processo, via /proc."""
    try:
        with open('/proc/%d/stat' % pid) as f:
            fields = f.read().rsplit(')', 1)[1].split()
        return (int(fields[11]) + int(fields[12])) / float(os.sysconf('SC_CLK_TCK'))
    except (IOError, OSError, IndexError, ValueError):
        return float('nan')


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument('--name', required=True, help='nome do cenário (subpasta de results/)')
    ap.add_argument('--rep', type=int, default=1, help='número da repetição')
    ap.add_argument('--topo', choices=('single', 'tree'), default='single')
    ap.add_argument('--depth', type=int, default=2)
    ap.add_argument('--fanout', type=int, default=3)
    ap.add_argument('--bw', type=float, default=0, help='banda dos enlaces em Mbit/s (0 = sem limite)')
    ap.add_argument('--interval', type=float, default=10, help='intervalo de polling do monitor (s)')
    ap.add_argument('--of-port', type=int, default=6653)
    args = ap.parse_args()

    outdir = os.path.join(ROOT, 'results', args.name, 'r%d' % args.rep)
    if not os.path.isdir(outdir):
        os.makedirs(outdir)
    subprocess.call('mn -c >/dev/null 2>&1', shell=True)

    # ---------------- controlador ----------------
    env = dict(os.environ, MONITOR_INTERVAL=str(args.interval),
               MONITOR_OUTDIR=outdir, MONITOR_QUIET='0')
    ryu_log = open(os.path.join(outdir, 'ryu.log'), 'w')
    ryu = subprocess.Popen(['ryu-manager', '--ofp-tcp-listen-port', str(args.of_port),
                            os.path.join(ROOT, 'monitor_traffic.py')],
                           stdout=ryu_log, stderr=subprocess.STDOUT, env=env, cwd=ROOT)
    if not wait_port(args.of_port):
        ryu.kill()
        sys.exit('Ryu não abriu a porta %d' % args.of_port)

    # ---------------- topologia ----------------
    lopts = {'bw': args.bw} if args.bw > 0 else {}
    if args.topo == 'single':
        topo = SingleSwitchTopo(k=3, lopts=lopts)
    else:
        topo = TreeTopo(depth=args.depth, fanout=args.fanout, lopts=lopts)
    net_kw = {'link': TCLink} if args.bw > 0 else {}
    net = Mininet(topo=topo, controller=None,
                  switch=partial(OVSSwitch, protocols='OpenFlow13'),
                  autoSetMacs=True, **net_kw)
    net.addController('c0', controller=RemoteController, ip='127.0.0.1',
                      port=args.of_port)
    net.start()

    hosts = sorted(net.hosts, key=lambda h: int(h.name[1:]))
    if args.topo == 'single':
        cli, srv, udp = 'h1', 'h2', 'h3'
    else:
        cli, srv, udp = hosts[0].name, hosts[-1].name, hosts[len(hosts) // 2].name
    srv_ip = net.get(srv).IP()
    sched = schedule(cli, srv, udp, srv_ip)

    events_f = open(os.path.join(outdir, 'events.csv'), 'w')
    events = csv.writer(events_f)
    events.writerow(['ts', 't', 'host', 'event', 'command'])

    def log_event(t, host, ev, cmd=''):
        events.writerow(['%.3f' % time.time(), t, host, ev, cmd])
        events_f.flush()
        print('[t=%3ss] %-4s %s' % (t, host, ev))

    cpu0 = cpu1 = float('nan')
    t0 = t_end = time.time()
    try:
        time.sleep(2 + len(net.switches) * 0.3)
        net.pingAll()  # aprende MACs/ARP antes de t0
        s = net.get(srv)
        s.cmd('iperf -s -i 2 > %s/iperf_tcp_server.txt 2>&1 &' % outdir)
        s.cmd('iperf -s -u -i 2 > %s/iperf_udp_server.txt 2>&1 &' % outdir)
        time.sleep(1)

        t0 = time.time()
        cpu0 = cpu_seconds(ryu.pid)
        log_event(0, '-', 'inicio')
        for (t_rel, hname, desc, cmd, fname) in sched:
            delay = t0 + t_rel - time.time()
            if delay > 0:
                time.sleep(delay)
            log_event(t_rel, hname, desc, cmd)
            net.get(hname).cmd('%s > %s/%s 2>&1 &' % (cmd, outdir, fname))

        delay = t0 + END_T - time.time()
        if delay > 0:
            time.sleep(delay)
        cpu1 = cpu_seconds(ryu.pid)
        t_end = time.time()
        log_event(END_T, '-', 'fim')

        with open(os.path.join(outdir, 'ovs_dump_flows.txt'), 'w') as f:
            for sw in net.switches:
                f.write('### %s\n' % sw.name)
                f.write(subprocess.check_output(
                    ['ovs-ofctl', '-O', 'OpenFlow13', 'dump-flows', sw.name]).decode())
    finally:
        for h in net.hosts:
            h.cmd('pkill -f iperf 2>/dev/null; pkill -f ping 2>/dev/null')
        net.stop()
        ryu.terminate()
        ryu.wait()
        ryu_log.close()
        events_f.close()

    with open(os.path.join(outdir, 'meta.txt'), 'w') as f:
        f.write('name=%s\nrep=%d\ntopo=%s\ndepth=%s\nfanout=%s\nn_switches=%d\n'
                'n_hosts=%d\nbw_mbps=%s\ninterval_s=%s\nt0=%.3f\n'
                'cli=%s\nsrv=%s\nudp=%s\nryu_cpu_s=%.3f\nryu_wall_s=%.3f\n'
                % (args.name, args.rep, args.topo,
                   args.depth if args.topo == 'tree' else '',
                   args.fanout if args.topo == 'tree' else '',
                   len(net.switches), len(net.hosts), args.bw, args.interval, t0,
                   cli, srv, udp, cpu1 - cpu0, t_end - t0))
    print('Resultados em', outdir)


if __name__ == '__main__':
    setLogLevel('info')
    main()
