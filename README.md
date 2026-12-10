# separar-duplicatas

Separa mídias duplicadas (fotos e vídeos) entre um acervo **canônico** e uma ou mais pastas de **origem**, com simulação por padrão, painel web local e retomada após interrupção.

## O que o programa faz

- Inventaria os volumes (canônico, origens e reserva) sem calcular hashes.
- Identifica duplicatas por SHA-256 e tamanho.
- Remove extras duplicados dentro do canônico, mantendo sempre uma cópia.
- Copia para o canônico o que ainda não existe nele, organizando por `AAAA/MM/DD/` (data confiável) ou `Sem data/`.
- Move para `Lixeira/` o que já foi conferido no canônico.
- Mantém o estado em SQLite, o que permite retomar o trabalho.

A data da mídia vem, nesta ordem, do EXIF (exige Pillow), do sidecar JSON do Google Takeout e do nome do arquivo. Sem nenhum deles, o arquivo vai para `Sem data`.

## O que o programa não faz

- Não apaga nem move nada sem confirmação explícita (`--aplicar` na linha de comando, ou digitar `APLICAR` no painel).
- Não sobrescreve arquivos: em caso de conflito, usa `nome_1.ext`, `nome_2.ext` e assim por diante.
- Não segue links simbólicos nem atravessa para outro dispositivo.
- Não expõe o painel na rede: ele escuta apenas em `127.0.0.1`.
- Não faz cópia entre dispositivos como substituto de um movimento que falhou.

## Regras de segurança

- Sem `--aplicar` (ou sem a confirmação no painel), nenhum arquivo de mídia é alterado.
- Um arquivo só sai de onde está depois de o destino ser relido com SHA-256 e tamanho idênticos.
- A última cópia de um conteúdo nunca é removida.
- Pastas no mesmo disco de `/` são **recusadas**, salvo `permitir_disco_do_sistema = true` no TOML ou a flag `--permitir-disco-do-sistema` no painel. Também são recusados `/`, `/boot`, `/home`, seus ancestrais e volumes com aparência de Windows.
- O diretório de estado não pode ficar dentro de nenhum volume de mídia.
- Exige-se espaço livre de pelo menos 105 % dos bytes a copiar.
- Apenas um processo por diretório de estado (trava exclusiva).

## Instalação

Requer Python 3.11 ou superior e Linux.

```bash
sudo mkdir -p /opt/separar-duplicatas
sudo chown "$USER" /opt/separar-duplicatas
git clone https://github.com/ealves612/separar-duplicatas.git /opt/separar-duplicatas
cd /opt/separar-duplicatas
python3 -m venv .venv
. .venv/bin/activate
pip install -e .
```

O Pillow é opcional e habilita a leitura de datas EXIF:

```bash
pip install -e ".[exif]"
```

Após a instalação, o comando `separar-duplicatas` equivale a `python -m separar_duplicatas`.

## Configuração

Copie `config.exemplo.toml` para `trabalho.toml` e ajuste:

```toml
nome = "Acervo de fotos"                 # obrigatório, 1–80 caracteres
estado = "~/.local/state/separar_duplicatas/acervo-de-fotos"  # obrigatório
workers = 4                              # 1–32; padrão 4
limite_ensaio = 0                        # 0 = sem limite; N = só N mídias por origem
# extensoes = [".jpg", ".png", ".mp4"]   # opcional; minúsculas com ponto

[seguranca]                              # opcional
exigir_montagem = false
permitir_disco_do_sistema = false

[canonico]
caminho = "/srv/midia/canonico"
# rotulo = "..."                         # opcional: confere o LABEL do findmnt

[[origens]]                              # uma ou mais, processadas em ordem
caminho = "/srv/midia/origem"

[reserva]                                # opcional
caminho = "/srv/midia/reserva"
```

## Linha de comando

```bash
# 1. Relatório dos volumes (use --json para saída em JSON)
python -m separar_duplicatas inventariar --config trabalho.toml

# 2. Simulação (padrão): nada é alterado
python -m separar_duplicatas executar --config trabalho.toml

# 3. Aplicação de fato
python -m separar_duplicatas executar --config trabalho.toml --aplicar --fase tudo
```

Opções de `executar`: `--fase {inventario,origem,extras,reserva,tudo}` (padrão `tudo`), `--workers N` (1–32), `--limite N` e `--aplicar`.

### Retomada e interrupção

Cada passo irreversível é gravado no SQLite antes do seguinte. Se o processo for interrompido (Ctrl+C, SIGTERM, falta de espaço), as cópias em andamento terminam ou o `.part` é apagado, o estado é registrado e o programa sai com código 3. **O mesmo comando continua de onde parou**, sem refazer o que já foi conferido. Ctrl+C nunca apaga um arquivo de origem sem a conferência de SHA-256 e tamanho no destino.

## Painel

```bash
python -m separar_duplicatas painel --porta 8766 --dados ~/.local/state/separar-duplicatas
```

- Escuta somente em `127.0.0.1`. O token de acesso é impresso no stdout ao subir e também aparece no HTML.
- Para acesso remoto, use túnel SSH a partir da sua máquina: `ssh -L 8766:127.0.0.1:8766 <usuario>@<servidor>` e abra `http://127.0.0.1:8766`.
- Aplicar no painel exige digitar `APLICAR`; sem isso, nada é movido.
- Os caminhos informados no painel passam pelas mesmas recusas de disco do sistema. A flag `--permitir-disco-do-sistema` as relaxa para o volume no mesmo disco de `/`; use só quando for deliberado.
- Porta ocupada: mensagem no stderr e código 2.

## systemd

A unidade fica em `deploy/separar-duplicatas.service`. Ela supõe o usuário `separar` e o ambiente virtual em `/opt/separar-duplicatas/.venv`.

```bash
sudo useradd --system --home /var/lib/separar-duplicatas --shell /usr/sbin/nologin separar
sudo cp deploy/separar-duplicatas.service /etc/systemd/system/
```

Edite `ReadWritePaths=` para incluir as pastas de mídia (por exemplo `/srv/midia`). Depois:

```bash
sudo systemctl daemon-reload
sudo systemctl enable --now separar-duplicatas
journalctl -u separar-duplicatas -n 50   # o token do painel aparece aqui; trate o journal como segredo
```

O usuário `separar` precisa de permissão de leitura e escrita nas pastas de mídia. A unidade usa `ProtectHome=yes` e `ProtectSystem=strict`.

## Docker

```bash
docker build -f deploy/Dockerfile -t separar-duplicatas .
docker run --rm --network host \
  -v separar-estado:/var/lib/separar-duplicatas \
  -v /srv/midia:/srv/midia \
  separar-duplicatas
```

Dentro de um contêiner, `127.0.0.1` é o próprio contêiner; por isso o exemplo usa `--network host`, mantendo o painel acessível só por túnel SSH. Nenhuma mídia entra na imagem: as pastas são montadas em tempo de execução. No servidor, a unidade systemd é a opção preferida.

## Testes

```bash
pip install -e ".[dev]"
pytest
```

## Licença

MIT. Veja o arquivo `LICENSE`.
