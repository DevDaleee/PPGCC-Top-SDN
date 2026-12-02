# -*- coding: utf-8 -*-
"""
monitor_traffic.py — Traffic Monitor para Ryu (OpenFlow 1.3)

Baseado na aplicação SimpleMonitor13 do Capítulo "Traffic Monitor" do livro
oficial do Ryu (Ryubook), estendida com:

  * Comutação L2 herdada de ``ryu.app.simple_switch_13.SimpleSwitch13``, com
    regras instaladas por 5-tupla (IP origem/destino, protocolo, portas L4)
    para que as estatísticas por fluxo diferenciem ICMP, TCP e UDP;
  * Thread cooperativa (``hub.spawn``) que consulta periodicamente
    OFPFlowStatsRequest e OFPPortStatsRequest em intervalo configurável;
  * Cálculo de vazão instantânea (kbit/s) e taxa de pacotes (pkt/s) a partir
    da variação dos contadores acumulados dividida pelo intervalo decorrido;
  * Exportação estruturada em CSV (séries temporais) e API REST/JSON
    (northbound) com o último snapshot de portas e fluxos;
  * Registro do custo do próprio monitoramento no canal de controle (bytes
    de requisição/resposta e RTT de cada consulta).

Configuração por variáveis de ambiente (todas opcionais):

  MONITOR_INTERVAL   intervalo de polling em segundos            (padrão: 10)
  MONITOR_OUTDIR     diretório dos CSVs                          (padrão: results/live)
  MONITOR_FLOW_IDLE  idle_timeout (s) das regras por 5-tupla     (padrão: 30)
  MONITOR_QUIET      "1" desativa as tabelas no terminal         (padrão: 0)

Execução:

  MONITOR_INTERVAL=2 ryu-manager --ofp-tcp-listen-port 6653 monitor_traffic.py

API REST (porta 8080 por padrão, alterável com --wsgi-port):

  GET /monitor/ports     último snapshot por porta (contadores + vazão)
  GET /monitor/flows     último snapshot por fluxo (contadores + vazão)
  GET /monitor/summary   intervalo, switches conectados e totais
"""

import csv
import json
import os
import time
from operator import attrgetter

from ryu.app import simple_switch_13
from ryu.app.wsgi import ControllerBase, WSGIApplication, route
from ryu.controller import ofp_event
from ryu.controller.handler import (CONFIG_DISPATCHER, DEAD_DISPATCHER,
                                    MAIN_DISPATCHER, set_ev_cls)
from ryu.lib import hub
from ryu.lib.packet import ether_types, ethernet, ipv4, packet, tcp, udp
from ryu.ofproto import ofproto_v1_3
from webob import Response

APP_INSTANCE_NAME = 'traffic_monitor_app'

# Campos de match exportados para o CSV de fluxos (ordem das colunas)
MATCH_FIELDS = ('in_port', 'eth_src', 'eth_dst', 'eth_type', 'ip_proto',
                'ipv4_src', 'ipv4_dst', 'tcp_src', 'tcp_dst',
                'udp_src', 'udp_dst')

PORT_CSV_HEADER = ['ts', 't_rel', 'dpid', 'port_no',
                   'rx_packets', 'tx_packets', 'rx_bytes', 'tx_bytes',
                   'rx_errors', 'tx_errors', 'rx_dropped', 'tx_dropped',
                   'interval_s', 'rx_kbps', 'tx_kbps', 'rx_pps', 'tx_pps']

FLOW_CSV_HEADER = (['ts', 't_rel', 'dpid', 'priority'] + list(MATCH_FIELDS) +
                   ['out_port', 'packet_count', 'byte_count', 'duration_s',
                    'interval_s', 'kbps', 'pps'])

CTRL_CSV_HEADER = ['ts', 't_rel', 'dpid', 'kind', 'request_bytes',
                   'reply_bytes', 'entries', 'rtt_ms']


def _port_name(ofp, port_no):
    """Nome legível para portas reservadas do OpenFlow."""
    names = {ofp.OFPP_CONTROLLER: 'CTRL', ofp.OFPP_FLOOD: 'FLOOD',
             ofp.OFPP_LOCAL: 'LOCAL', ofp.OFPP_ANY: 'ANY'}
    return names.get(port_no, str(port_no))


class TrafficMonitor13(simple_switch_13.SimpleSwitch13):
    """Switch L2 de aprendizagem + monitor de tráfego periódico (OF 1.3)."""

    OFP_VERSIONS = [ofproto_v1_3.OFP_VERSION]
    _CONTEXTS = {'wsgi': WSGIApplication}

    def __init__(self, *args, **kwargs):
        super(TrafficMonitor13, self).__init__(*args, **kwargs)

        # ---------------- configuração ----------------
        self.interval = float(os.environ.get('MONITOR_INTERVAL', '10'))
        self.flow_idle = int(os.environ.get('MONITOR_FLOW_IDLE', '30'))
        self.quiet = os.environ.get('MONITOR_QUIET', '0') == '1'
        self.outdir = os.environ.get('MONITOR_OUTDIR', 'results/live')
        os.makedirs(self.outdir, exist_ok=True)

        # ---------------- estado ----------------
        self.datapaths = {}          # dpid -> datapath conectado
        self.t0 = time.time()        # referência para t_rel nos CSVs
        # Último valor acumulado visto, para calcular a taxa por diferença:
        #   (dpid, port_no) -> (rx_bytes, tx_bytes, rx_pkts, tx_pkts, t)
        self.port_prev = {}
        #   flow_key -> (byte_count, packet_count, duration_s)
        self.flow_prev = {}
        # Snapshot mais recente servido pela API REST
        self.latest_ports = {}
        self.latest_flows = {}
        # Instante de envio de cada requisição, para medir o RTT
        self.pending = {}            # (dpid, kind) -> (t_envio, bytes_req)

        # ---------------- saída CSV ----------------
        self._csv = {}
        for name, header in (('port_stats', PORT_CSV_HEADER),
                             ('flow_stats', FLOW_CSV_HEADER),
                             ('control_overhead', CTRL_CSV_HEADER)):
            fh = open(os.path.join(self.outdir, name + '.csv'), 'w', newline='')
            writer = csv.writer(fh)
            writer.writerow(header)
            self._csv[name] = (fh, writer)

        # ---------------- API REST (northbound) ----------------
        wsgi = kwargs['wsgi']
        wsgi.register(MonitorRestController, {APP_INSTANCE_NAME: self})

        # ---------------- thread cooperativa de polling ----------------
        # hub.spawn cria uma green thread (eventlet): ela divide o mesmo
        # processo com os handlers OpenFlow e cede a CPU em hub.sleep().
        self.monitor_thread = hub.spawn(self._monitor)
        self.logger.info('TrafficMonitor13: intervalo=%.1fs, CSV em %s',
                         self.interval, os.path.abspath(self.outdir))

    # =====================================================================
    # Comutação L2 (especialização do SimpleSwitch13)
    # =====================================================================
    def add_flow(self, datapath, priority, match, actions, buffer_id=None,
                 idle_timeout=0):
        """Igual ao SimpleSwitch13.add_flow, mas aceita idle_timeout."""
        ofproto = datapath.ofproto
        parser = datapath.ofproto_parser
        inst = [parser.OFPInstructionActions(ofproto.OFPIT_APPLY_ACTIONS,
                                             actions)]
        kwargs = dict(datapath=datapath, priority=priority, match=match,
                      instructions=inst, idle_timeout=idle_timeout)
        if buffer_id is not None and buffer_id != ofproto.OFP_NO_BUFFER:
            kwargs['buffer_id'] = buffer_id
        datapath.send_msg(parser.OFPFlowMod(**kwargs))

    @set_ev_cls(ofp_event.EventOFPPacketIn, MAIN_DISPATCHER)
    def _packet_in_handler(self, ev):
        """Aprende MAC->porta e instala regra para o fluxo.

        Sobrescreve o handler do SimpleSwitch13. A decisão de encaminhamento
        continua sendo puramente L2 (tabela MAC), mas para pacotes IPv4 a
        regra instalada casa também IP/protocolo/portas L4. Assim cada
        conversa (ping, iperf TCP, iperf UDP) ganha contadores próprios nas
        OFPFlowStatsReply, sem alterar o caminho dos pacotes.
        """
        msg = ev.msg
        datapath = msg.datapath
        ofproto = datapath.ofproto
        parser = datapath.ofproto_parser
        in_port = msg.match['in_port']

        pkt = packet.Packet(msg.data)
        eth = pkt.get_protocols(ethernet.ethernet)[0]
        if eth.ethertype == ether_types.ETH_TYPE_LLDP:
            return  # ignora LLDP

        dst, src = eth.dst, eth.src
        dpid = datapath.id
        self.mac_to_port.setdefault(dpid, {})
        self.mac_to_port[dpid][src] = in_port          # aprendizagem

        out_port = self.mac_to_port[dpid].get(dst, ofproto.OFPP_FLOOD)
        actions = [parser.OFPActionOutput(out_port)]

        if out_port != ofproto.OFPP_FLOOD:
            ip = pkt.get_protocol(ipv4.ipv4)
            if ip is not None:
                # Regra por 5-tupla (prioridade maior que a regra L2)
                fields = dict(in_port=in_port, eth_src=src, eth_dst=dst,
                              eth_type=ether_types.ETH_TYPE_IP,
                              ipv4_src=ip.src, ipv4_dst=ip.dst,
                              ip_proto=ip.proto)
                t = pkt.get_protocol(tcp.tcp)
                u = pkt.get_protocol(udp.udp)
                if t is not None:
                    fields.update(tcp_src=t.src_port, tcp_dst=t.dst_port)
                elif u is not None:
                    fields.update(udp_src=u.src_port, udp_dst=u.dst_port)
                match = parser.OFPMatch(**fields)
                priority, idle = 10, self.flow_idle
            else:
                # Tráfego não-IP (ex.: ARP): regra L2 do Ryubook acrescida
                # de eth_type. Sem esse campo, a regra criada pela resposta
                # ARP (h2->h1) também casaria o tráfego IP de volta, e os
                # ACKs TCP / ICMP echo-reply nunca ganhariam regra própria.
                match = parser.OFPMatch(in_port=in_port, eth_dst=dst,
                                        eth_src=src, eth_type=eth.ethertype)
                priority, idle = 1, 0

            if msg.buffer_id != ofproto.OFP_NO_BUFFER:
                self.add_flow(datapath, priority, match, actions,
                              msg.buffer_id, idle_timeout=idle)
                return
            self.add_flow(datapath, priority, match, actions,
                          idle_timeout=idle)

        data = msg.data if msg.buffer_id == ofproto.OFP_NO_BUFFER else None
        out = parser.OFPPacketOut(datapath=datapath, buffer_id=msg.buffer_id,
                                  in_port=in_port, actions=actions, data=data)
        datapath.send_msg(out)

    # =====================================================================
    # Registro de switches e laço de monitoramento
    # =====================================================================
    @set_ev_cls(ofp_event.EventOFPStateChange,
                [MAIN_DISPATCHER, DEAD_DISPATCHER])
    def _state_change_handler(self, ev):
        """Mantém a lista de datapaths ativos que serão consultados."""
        datapath = ev.datapath
        if ev.state == MAIN_DISPATCHER:
            if datapath.id not in self.datapaths:
                self.logger.info('registrando datapath %016x', datapath.id)
                self.datapaths[datapath.id] = datapath
        elif ev.state == DEAD_DISPATCHER:
            if datapath.id in self.datapaths:
                self.logger.info('removendo datapath %016x', datapath.id)
                del self.datapaths[datapath.id]

    def _monitor(self):
        """Green thread: a cada `interval` segundos consulta todos os switches."""
        while True:
            for dp in list(self.datapaths.values()):
                self._request_stats(dp)
            hub.sleep(self.interval)

    def _request_stats(self, datapath):
        """Envia OFPFlowStatsRequest e OFPPortStatsRequest a um switch."""
        ofproto = datapath.ofproto
        parser = datapath.ofproto_parser

        req = parser.OFPFlowStatsRequest(datapath)       # todas as tabelas/regras
        datapath.send_msg(req)
        self.pending[(datapath.id, 'flow')] = (time.time(), len(req.buf))

        req = parser.OFPPortStatsRequest(datapath, 0, ofproto.OFPP_ANY)
        datapath.send_msg(req)
        self.pending[(datapath.id, 'port')] = (time.time(), len(req.buf))

    def _log_overhead(self, ev, kind, entries):
        """Registra bytes trafegados no canal de controle e RTT da consulta."""
        now = time.time()
        dpid = ev.msg.datapath.id
        sent, req_bytes = self.pending.pop((dpid, kind), (None, 0))
        rtt_ms = (now - sent) * 1000.0 if sent else ''
        self._write('control_overhead', [
            '%.3f' % now, '%.3f' % (now - self.t0), dpid, kind, req_bytes,
            len(ev.msg.buf), entries,
            '%.3f' % rtt_ms if rtt_ms != '' else ''])

    # =====================================================================
    # Estatísticas de portas
    # =====================================================================
    @set_ev_cls(ofp_event.EventOFPPortStatsReply, MAIN_DISPATCHER)
    def _port_stats_reply_handler(self, ev):
        body = ev.msg.body
        dpid = ev.msg.datapath.id
        ofp = ev.msg.datapath.ofproto
        now = time.time()
        self._log_overhead(ev, 'port', len(body))

        rows = []
        for stat in sorted(body, key=attrgetter('port_no')):
            key = (dpid, stat.port_no)
            # Tempo segundo o próprio switch (duração da porta), mais preciso
            # que o relógio do controlador por não incluir atraso de rede.
            t_sw = stat.duration_sec + stat.duration_nsec * 1e-9
            cur = (stat.rx_bytes, stat.tx_bytes, stat.rx_packets,
                   stat.tx_packets, t_sw)
            prev = self.port_prev.get(key)
            self.port_prev[key] = cur

            dt = rx_kbps = tx_kbps = rx_pps = tx_pps = None
            if prev is not None:
                dt = cur[4] - prev[4]
                if dt > 0 and cur[0] >= prev[0] and cur[1] >= prev[1]:
                    # vazão = Δbytes * 8 / Δt   (bit/s) -> /1000 = kbit/s
                    rx_kbps = (cur[0] - prev[0]) * 8.0 / dt / 1000.0
                    tx_kbps = (cur[1] - prev[1]) * 8.0 / dt / 1000.0
                    rx_pps = (cur[2] - prev[2]) / dt
                    tx_pps = (cur[3] - prev[3]) / dt
                else:
                    dt = None  # contador zerado/porta reiniciada

            rec = {
                'dpid': dpid, 'port_no': _port_name(ofp, stat.port_no),
                'rx_packets': stat.rx_packets, 'tx_packets': stat.tx_packets,
                'rx_bytes': stat.rx_bytes, 'tx_bytes': stat.tx_bytes,
                'rx_errors': stat.rx_errors, 'tx_errors': stat.tx_errors,
                'rx_dropped': stat.rx_dropped, 'tx_dropped': stat.tx_dropped,
                'interval_s': dt, 'rx_kbps': rx_kbps, 'tx_kbps': tx_kbps,
                'rx_pps': rx_pps, 'tx_pps': tx_pps, 'ts': now,
            }
            self.latest_ports['%016x:%s' % key] = rec
            rows.append(rec)
            self._write('port_stats', ['%.3f' % now, '%.3f' % (now - self.t0)] +
                        [_fmt(rec[c]) for c in PORT_CSV_HEADER[2:]])

        if not self.quiet:
            self._print_ports(dpid, rows)

    # =====================================================================
    # Estatísticas de fluxos
    # =====================================================================
    @set_ev_cls(ofp_event.EventOFPFlowStatsReply, MAIN_DISPATCHER)
    def _flow_stats_reply_handler(self, ev):
        body = ev.msg.body
        dpid = ev.msg.datapath.id
        ofp = ev.msg.datapath.ofproto
        now = time.time()
        self._log_overhead(ev, 'flow', len(body))

        rows = []
        seen = set()
        for stat in body:
            if stat.priority == 0:
                continue  # regra table-miss (envio ao controlador)
            match = {f: stat.match.get(f) for f in MATCH_FIELDS}
            out_port = self._out_port(stat, ofp)
            key = (dpid, stat.priority) + tuple(match[f] for f in MATCH_FIELDS)
            seen.add(key)

            dur = stat.duration_sec + stat.duration_nsec * 1e-9
            prev = self.flow_prev.get(key)
            self.flow_prev[key] = (stat.byte_count, stat.packet_count, dur)

            dt = kbps = pps = None
            if prev is not None and dur > prev[2] and stat.byte_count >= prev[0]:
                dt = dur - prev[2]
                kbps = (stat.byte_count - prev[0]) * 8.0 / dt / 1000.0
                pps = (stat.packet_count - prev[1]) / dt
            elif prev is None and dur > 0:
                # Primeira observação: média desde a criação da regra
                dt = dur
                kbps = stat.byte_count * 8.0 / dur / 1000.0
                pps = stat.packet_count / dur

            rec = dict(match)
            rec.update(dpid=dpid, priority=stat.priority, out_port=out_port,
                       packet_count=stat.packet_count,
                       byte_count=stat.byte_count, duration_s=round(dur, 3),
                       interval_s=dt, kbps=kbps, pps=pps, ts=now)
            rows.append(rec)
            self._write('flow_stats', ['%.3f' % now, '%.3f' % (now - self.t0)] +
                        [_fmt(rec[c]) for c in FLOW_CSV_HEADER[2:]])

        # Snapshot REST: apenas regras presentes nesta resposta
        self.latest_flows = {k: v for k, v in self.latest_flows.items()
                             if v['dpid'] != dpid}
        for rec in rows:
            self.latest_flows[_flow_label(rec)] = rec
        # Esquece regras que expiraram (idle_timeout)
        for k in [k for k in self.flow_prev if k[0] == dpid and k not in seen]:
            del self.flow_prev[k]

        if not self.quiet:
            self._print_flows(dpid, rows)

    @staticmethod
    def _out_port(stat, ofp):
        """Extrai a(s) porta(s) de saída das instruções da regra."""
        ports = []
        for inst in stat.instructions:
            for act in getattr(inst, 'actions', []):
                if hasattr(act, 'port'):
                    ports.append(_port_name(ofp, act.port))
        return '|'.join(ports)

    # =====================================================================
    # Saída no terminal e CSV
    # =====================================================================
    def _write(self, name, row):
        fh, writer = self._csv[name]
        writer.writerow(row)
        fh.flush()

    def _print_ports(self, dpid, rows):
        self.logger.info('')
        self.logger.info('[t=%7.1fs] PORTAS  dpid=%016x', time.time() - self.t0, dpid)
        self.logger.info('port  rx-pkts    rx-bytes     rx-err tx-pkts    '
                         'tx-bytes     tx-err   rx-Mbit/s  tx-Mbit/s')
        self.logger.info('----- ---------- ------------ ------ ---------- '
                         '------------ ------ ---------- ----------')
        for r in rows:
            self.logger.info('%5s %10d %12d %6d %10d %12d %6d %10s %10s',
                             r['port_no'], r['rx_packets'], r['rx_bytes'],
                             r['rx_errors'], r['tx_packets'], r['tx_bytes'],
                             r['tx_errors'], _mbps(r['rx_kbps']),
                             _mbps(r['tx_kbps']))

    def _print_flows(self, dpid, rows):
        self.logger.info('')
        self.logger.info('[t=%7.1fs] FLUXOS  dpid=%016x  (%d regras)',
                         time.time() - self.t0, dpid, len(rows))
        self.logger.info('in  fluxo                                        out   '
                         'packets      bytes        Mbit/s    pkt/s')
        self.logger.info('--- -------------------------------------------- ----- '
                         '------------ ------------ --------- --------')
        for r in sorted(rows, key=lambda r: (r['in_port'] or 0, _flow_label(r))):
            self.logger.info('%3s %-44s %5s %12d %12d %9s %8s',
                             r['in_port'], _flow_label(r)[:44], r['out_port'],
                             r['packet_count'], r['byte_count'],
                             _mbps(r['kbps']),
                             '-' if r['pps'] is None else '%.1f' % r['pps'])


def _fmt(v):
    """Formata valores para o CSV (None -> vazio, float com 3 casas)."""
    if v is None:
        return ''
    if isinstance(v, float):
        return '%.3f' % v
    return v


def _mbps(kbps):
    return '-' if kbps is None else '%.3f' % (kbps / 1000.0)


def _flow_label(r):
    """Descrição curta de uma regra: 'TCP 10.0.0.1:5432>10.0.0.2:5001'."""
    proto = {1: 'ICMP', 6: 'TCP', 17: 'UDP'}.get(r.get('ip_proto'))
    if r.get('ipv4_src'):
        sp = r.get('tcp_src') or r.get('udp_src')
        dp = r.get('tcp_dst') or r.get('udp_dst')
        src = r['ipv4_src'] + (':%s' % sp if sp else '')
        dst = r['ipv4_dst'] + (':%s' % dp if dp else '')
        return '%s %s>%s' % (proto or r.get('ip_proto'), src, dst)
    return 'L2 %s>%s' % (r.get('eth_src'), r.get('eth_dst'))


class MonitorRestController(ControllerBase):
    """Interface northbound: exporta o último snapshot em JSON."""

    def __init__(self, req, link, data, **config):
        super(MonitorRestController, self).__init__(req, link, data, **config)
        self.app = data[APP_INSTANCE_NAME]

    @staticmethod
    def _json(obj):
        return Response(content_type='application/json', charset='utf-8',
                        body=json.dumps(obj, indent=2, default=str))

    @route('monitor', '/monitor/ports', methods=['GET'])
    def ports(self, req, **kwargs):
        return self._json(self.app.latest_ports)

    @route('monitor', '/monitor/flows', methods=['GET'])
    def flows(self, req, **kwargs):
        return self._json(self.app.latest_flows)

    @route('monitor', '/monitor/summary', methods=['GET'])
    def summary(self, req, **kwargs):
        ports = self.app.latest_ports.values()
        return self._json({
            'interval_s': self.app.interval,
            'datapaths': ['%016x' % d for d in self.app.datapaths],
            'n_ports': len(self.app.latest_ports),
            'n_flows': len(self.app.latest_flows),
            'total_rx_kbps': sum(p['rx_kbps'] or 0 for p in ports),
            'total_tx_kbps': sum(p['tx_kbps'] or 0 for p in ports),
        })
