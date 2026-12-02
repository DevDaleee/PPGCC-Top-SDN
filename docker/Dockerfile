# Ambiente de laboratório SDN: Open vSwitch + Mininet + Ryu (OpenFlow 1.3) + iperf
# Ubuntu 20.04 é usado porque o Ryu (projeto descontinuado) não é compatível
# com Python >= 3.10; o pacote python3-ryu do focal (Python 3.8) funciona sem ajustes.
FROM ubuntu:20.04

ENV DEBIAN_FRONTEND=noninteractive \
    PYTHONUNBUFFERED=1

RUN apt-get update && apt-get install -y --no-install-recommends \
        openvswitch-switch openvswitch-common \
        mininet \
        python3-ryu \
        python3-matplotlib \
        iperf iputils-ping iproute2 net-tools ethtool \
        tcpdump curl jq tmux procps less \
    && rm -rf /var/lib/apt/lists/*

WORKDIR /workspace
COPY docker/entrypoint.sh /usr/local/bin/entrypoint.sh
RUN chmod +x /usr/local/bin/entrypoint.sh

ENTRYPOINT ["/usr/local/bin/entrypoint.sh"]
CMD ["bash"]
