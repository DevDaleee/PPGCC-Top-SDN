# Telemetria Programável com Ryu — Traffic Monitor (OpenFlow 1.3)

Projeto final da disciplina **CPPGCC/CCN005 — Tópicos Especiais em Redes de Computadores (SDN)**,
PPGCC/UFPI (CSHNB).

Implementação e validação experimental de um **monitor de tráfego** no controlador
[Ryu](https://ryu-sdn.org/), baseado na aplicação `SimpleMonitor13` do capítulo
*Traffic Monitor* do livro oficial do Ryu, executado sobre o **Mininet** com
**Open vSwitch** em **OpenFlow 1.3**.

> 📄 Artigo (SBC): [`docs/artigo/artigo.pdf`](docs/artigo/artigo.pdf) · 🖥️ Slides: [`docs/slides/slides.pptx`](docs/slides/slides.pptx) · 🎬 Vídeo: [youtu.be/xNg-JboWi3M](https://youtu.be/xNg-JboWi3M)

---

## O que o `monitor_traffic.py` faz

| Requisito | Como foi implementado |
|---|---|
| Herança e comutação L2 | `TrafficMonitor13` herda de `ryu.app.simple_switch_13.SimpleSwitch13` (switch de aprendizagem MAC). Para IPv4, a regra instalada casa a 5-tupla (IP src/dst, protocolo, portas L4) — o encaminhamento continua sendo decidido pela tabela MAC, mas cada conversa ganha contadores próprios. |
| Thread cooperativa periódica | `hub.spawn(self._monitor)` cria uma *green thread* (eventlet) que, a cada `MONITOR_INTERVAL` segundos (padrão 10), consulta todos os switches registrados via `EventOFPStateChange`. |
| `OFPFlowStatsRequest` | `OFPFlowStatsReply` decodificada: datapath ID, prioridade, porta de entrada/saída, MACs, IPs, protocolo, portas TCP/UDP, `packet_count`, `byte_count`, `duration`. |
| `OFPPortStatsRequest` | `OFPPortStatsReply` decodificada: `rx/tx_packets`, `rx/tx_bytes`, `rx/tx_errors`, `rx/tx_dropped`. |
| Vazão instantânea | `vazão (kbit/s) = Δbytes × 8 / Δt / 1000`, com Δt obtido da duração reportada pelo próprio switch (`duration_sec + duration_nsec`), o que elimina o atraso do canal de controle do denominador. Também calcula pacotes/s. |
| Exportação estruturada | CSV (`port_stats.csv`, `flow_stats.csv`, `control_overhead.csv`) e API REST/JSON (`/monitor/ports`, `/monitor/flows`, `/monitor/summary`, porta 8080). |
| Custo do monitoramento | Para cada consulta registra bytes de requisição/resposta no canal OpenFlow e o RTT (ms). |

Saída no terminal (a cada intervalo):

```
[t=   36.0s] PORTAS  dpid=0000000000000001
port  rx-pkts    rx-bytes     rx-err tx-pkts    tx-bytes     tx-err   rx-Mbit/s  tx-Mbit/s
----- ---------- ------------ ------ ---------- ------------ ------ ---------- ----------
    1      ...
[t=   36.0s] FLUXOS  dpid=0000000000000001  (8 regras)
in  fluxo                                        out   packets      bytes        Mbit/s    pkt/s
  1 TCP 10.0.0.1:44900>10.0.0.2:5001                 2      ...
  3 UDP 10.0.0.3:58395>10.0.0.2:5001                 2      ...
```

## Estrutura do repositório

```
monitor_traffic.py         controlador Ryu (Traffic Monitor + switch L2 + REST)
docker/Dockerfile          ambiente Ubuntu 20.04 + OVS + Mininet + Ryu + iperf
docker/entrypoint.sh       inicia o Open vSwitch dentro do container
scripts/run_experiment.py  executa um cenário completo (Ryu + Mininet + tráfego)
scripts/run_all.sh         roda todos os cenários do artigo e gera os gráficos
scripts/plot_results.py    gráficos (PNG/PDF) e tabela de validação
results/<cenário>/         dados brutos de cada execução
results/figures/           figuras e summary.md usados no artigo
docs/artigo/               artigo (LaTeX, modelo SBC) e PDF compilado
docs/slides/               slides da apresentação (.pptx) e roteiro do vídeo
```

## Pré-requisitos

**Opção A — Docker (recomendado; testado no macOS Apple Silicon com Docker Desktop)**

- Docker Desktop ≥ 4.x (o kernel LinuxKit já traz o datapath do Open vSwitch embutido)

**Opção B — Linux nativo / VM (Ubuntu 20.04)**

```bash
sudo apt install openvswitch-switch mininet python3-ryu iperf python3-matplotlib
```

> O Ryu não é compatível com Python ≥ 3.10; use Ubuntu 20.04 (Python 3.8) ou um
> virtualenv com Python 3.8/3.9 (`pip install ryu==4.34 eventlet==0.30.2`).

## Passo a passo — reprodução manual (como no enunciado)

### 1. Subir o ambiente (Docker)

```bash
docker build -t sdn-monitor -f docker/Dockerfile .
docker run -d --name sdnlab --privileged -v "$PWD":/workspace sdn-monitor sleep infinity
```

Abra **dois terminais** no container: `docker exec -it sdnlab bash`.

### 2. Terminal 1 — controlador Ryu

```bash
cd /workspace
MONITOR_INTERVAL=10 ryu-manager --ofp-tcp-listen-port 6653 monitor_traffic.py
```

Variáveis opcionais: `MONITOR_INTERVAL` (s, padrão 10), `MONITOR_OUTDIR`
(padrão `results/live`), `MONITOR_FLOW_IDLE` (idle_timeout das regras, padrão 30),
`MONITOR_QUIET=1` (sem tabelas no terminal).

### 3. Terminal 2 — Mininet

```bash
mn --topo single,3 --controller remote,ip=127.0.0.1,port=6653 \
   --switch ovsk,protocols=OpenFlow13
```

(fora do container, use `sudo mn ...`). Para limitar os enlaces e observar
saturação, acrescente `--link tc,bw=20`.

### 4. Geração de tráfego (no prompt `mininet>`)

```bash
# Tráfego leve (ICMP)
mininet> h1 ping -c 10 h2

# Servidores iperf em h2 (TCP e UDP)
mininet> h2 iperf -s &
mininet> h2 iperf -s -u &

# Fluxo TCP contínuo h1 -> h2 (30 s, relatório a cada 2 s)
mininet> h1 iperf -c 10.0.0.2 -t 30 -i 2

# Fluxo UDP h3 -> h2 limitado a 10 Mbit/s
mininet> h3 iperf -c 10.0.0.2 -u -b 10M -t 30
```

Para rodar TCP e UDP **simultaneamente** (disputa pelo enlace de h2):

```bash
mininet> h1 iperf -c 10.0.0.2 -t 30 -i 2 > /tmp/tcp.txt &
mininet> h3 iperf -c 10.0.0.2 -u -b 10M -t 30 -i 2
```

Observe no Terminal 1 as tabelas de portas e fluxos atualizando a vazão.

### 5. Consultar a API REST (Terminal 3)

```bash
docker exec -it sdnlab bash
curl -s localhost:8080/monitor/summary | jq
curl -s localhost:8080/monitor/ports   | jq
curl -s localhost:8080/monitor/flows   | jq
```

## Reprodução automatizada dos experimentos do artigo

```bash
docker exec -it sdnlab bash -c "cd /workspace && bash scripts/run_all.sh"
```

Cada execução dura ≈ 100 s (lote completo ≈ 70 min) e segue o cronograma:

| t (s) | evento |
|---|---|
| 0–5 | rede ociosa |
| 5–89 | `h1 ping h2` (1 pkt/s) |
| 15–45 | `h1 iperf -c h2` TCP |
| 30–60 | `h3 iperf -c h2 -u -b 10M` UDP |
| 90 | fim |

Cenários: `unlimited_i2` (topologia do enunciado, polling 2 s), `bw20_i{1,2,5,10}`
(enlaces de 20 Mbit/s, polling de 1, 2, 5 e 10 s), 5 repetições cada, e
`tree_d{1,2,3}` (árvore fanout 3 com 1, 4 e 13 switches), 3 repetições cada.
Resultados brutos em `results/<cenário>/r<N>/`. Os logs brutos de `tree_d3` (~116 MB) não estão no repositório;
seus agregados estão em `results/figures/scaling.{md,csv}` e são regenerados ao rodar `run_all.sh`. Use `REPS=1 TREE_REPS=1` para um teste rápido. Os gráficos vão para
`results/figures/` e a tabela de validação para `results/figures/summary.md`.

Um cenário isolado:

```bash
python2 scripts/run_experiment.py --name meu_teste --bw 20 --interval 2 --rep 1
python2 scripts/run_experiment.py --name arvore --topo tree --depth 2 --fanout 3 --bw 20 --interval 2
python3 scripts/plot_results.py
```

## Resultados

Média ± IC95% (t de Student) sobre 5 repetições por cenário (árvores: 3).
Tabelas completas em `results/figures/summary.md` e `results/figures/scaling.md`.

| Cenário | TCP Ryu (Mbit/s) | TCP iperf (Mbit/s) | Erro (%) | Controle (B/s) | Re-otimizações evento / periódico |
|---|---|---|---|---|---|
| sem limite, polling 2 s | 103 560 ± 4 503 | 103 447 ± 4 875 | 0,12 ± 0,52 | 1 041 ± 4 | – |
| 20 Mbit/s, polling 1 s | 17,58 ± 0,25 | 17,54 ± 0,22 | 0,22 ± 0,32 | 2 051 ± 2 | 4 / 93 |
| 20 Mbit/s, polling 2 s | 17,53 ± 0,25 | 17,50 ± 0,27 | 0,16 ± 0,71 | 1 040 ± 2 | 4 / 46 |
| 20 Mbit/s, polling 5 s | 17,56 ± 0,28 | 17,55 ± 0,11 | 0,07 ± 1,00 | 443 ± 2 | 3 / 17 |
| 20 Mbit/s, polling 10 s | 17,47 ± 0,18 | 17,43 ± 0,22 | 0,23 ± 0,32 | 239 ± 2 | 3 / 8 |

Na disputa (30–45 s, enlace de 20 Mbit/s) a porta para h2 satura em 19,60 Mbit/s:
o TCP recua para 8,81 Mbit/s e o UDP mantém 10,79 Mbit/s.

**Escalabilidade** (`tree,depth=1..3,fanout=3`, polling 2 s):

| Switches | Tráfego de consulta | RTT p95 FlowStats | CPU do Ryu |
|---|---|---|---|
| 1 | 1,0 kB/s | 4,4 ms | 0,4 % |
| 4 | 15,9 kB/s | 59 ms | 2,2 % |
| 13 | 219 kB/s | 570 ms | 15,6 % |

## Ponte para a dissertação (Trilha A) — `scripts/telemetry_bridge.py`

Converte a telemetria em entradas para um otimizador GA + ML de alocação de VNFs/SFC:
estado do substrato (utilização, capacidade residual, enlaces ociosos, potência
estimada), demanda por fluxo, *features* para preditores (lags, EWMA, Δ) e gatilhos
de re-otimização orientados a eventos.

```bash
# offline, sobre um cenário já executado
python3 scripts/telemetry_bridge.py --scenario bw20_i1 --rep 1 --capacity 20 --interval-hint 1
# online, consumindo a API REST do monitor em execução
python3 scripts/telemetry_bridge.py --rest http://127.0.0.1:8080 --capacity 20
```

## Artigo

`docs/artigo/artigo.tex` (modelo SBC). Para compilar sem LaTeX local:

```bash
docker build -t sbc-latex docker/latex
docker run --rm -v "$PWD":/w -w /w/docs/artigo sbc-latex latexmk -pdf artigo.tex
```

## Referências

- Ryu SDN Framework — *Traffic Monitor* (Ryubook, cap. 3). https://osrg.github.io/ryu-book/en/html/traffic_monitor.html
- Open Networking Foundation. *OpenFlow Switch Specification 1.3.0*.
- Mininet — http://mininet.org
