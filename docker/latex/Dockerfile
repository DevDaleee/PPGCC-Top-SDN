# Compilação do artigo (modelo SBC) sem instalar LaTeX no host
FROM ubuntu:22.04
ENV DEBIAN_FRONTEND=noninteractive
RUN apt-get update && apt-get install -y --no-install-recommends \
      texlive-latex-recommended texlive-latex-extra texlive-fonts-recommended \
      texlive-lang-portuguese texlive-pictures texlive-science latexmk poppler-utils \
    && rm -rf /var/lib/apt/lists/*
WORKDIR /doc
