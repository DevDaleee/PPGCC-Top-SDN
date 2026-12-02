#!/bin/bash
# Executa todos os cenários do artigo (≈ 70 min), gera os gráficos e roda a
# ponte da Trilha A.  Uso (dentro do container):  bash scripts/run_all.sh
#
# As repetições são intercaladas (laço externo = repetição) para que variações
# de carga do host ao longo do tempo se distribuam entre os cenários.
set -e
cd "$(dirname "$0")/.."
REPS=${REPS:-5}
TREE_REPS=${TREE_REPS:-3}

for r in $(seq 1 "$REPS"); do
    # Topologia exatamente como no enunciado (enlaces sem limite)
    python2 scripts/run_experiment.py --name unlimited_i2 --bw 0 --interval 2 --rep "$r"
    # Enlaces de 20 Mbit/s: saturação/disputa TCP x UDP, variando o polling
    for i in 1 2 5 10; do
        python2 scripts/run_experiment.py --name bw20_i$i --bw 20 --interval $i --rep "$r"
    done
done

# Escalabilidade: árvore fanout 3, profundidade 1..3 (1, 4 e 13 switches)
for r in $(seq 1 "$TREE_REPS"); do
    for d in 1 2 3; do
        python2 scripts/run_experiment.py --name tree_d$d --topo tree --depth $d \
            --fanout 3 --bw 20 --interval 2 --rep "$r"
    done
done

# Ponte para a dissertação (Trilha A): estado, features, eventos
for i in 1 2 5 10; do
    for r in $(seq 1 "$REPS"); do
        python3 scripts/telemetry_bridge.py --scenario bw20_i$i --rep "$r" \
            --capacity 20 --interval-hint $i > /dev/null
    done
done

python3 scripts/plot_results.py
