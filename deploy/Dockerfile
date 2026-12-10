# Dentro do contêiner, 127.0.0.1 é o próprio contêiner: a porta não fica acessível
# pelo host. No servidor, prefira a unidade systemd ou network_mode: host com túnel.
# Nenhuma mídia é copiada para a imagem; monte as pastas em tempo de execução.
FROM python:3.12-slim

ENV PYTHONUNBUFFERED=1 PIP_NO_CACHE_DIR=1

WORKDIR /app
COPY pyproject.toml ./
COPY src ./src
RUN pip install ".[exif]"

RUN useradd --system --create-home --shell /usr/sbin/nologin separar \
    && mkdir -p /var/lib/separar-duplicatas \
    && chown separar:separar /var/lib/separar-duplicatas

USER separar
VOLUME ["/var/lib/separar-duplicatas"]
EXPOSE 8766

CMD ["python", "-m", "separar_duplicatas", "painel", "--porta", "8766", "--dados", "/var/lib/separar-duplicatas"]
