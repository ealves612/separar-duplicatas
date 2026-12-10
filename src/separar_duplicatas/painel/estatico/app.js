(function () {
  "use strict";

  var ROTULO_SITUACAO = {
    parado: "Parado",
    simulando: "Simulando",
    aplicando: "Aplicando",
    parando: "Parando",
    concluido: "Concluído",
    concluido_com_erros: "Concluído com erros",
    bloqueado: "Bloqueado",
    interrompido: "Interrompido"
  };
  var CLASSE_SITUACAO = {
    parado: "neutro",
    simulando: "ativo",
    aplicando: "ativo",
    parando: "aviso",
    concluido: "ok",
    concluido_com_erros: "aviso",
    bloqueado: "erro",
    interrompido: "aviso"
  };
  var ROTULO_FASE = { inventario: "Inventário", origem: "Origem", extras: "Extras", reserva: "Reserva", tudo: "Tudo" };
  var VIVAS = { simulando: 1, aplicando: 1, parando: 1 };

  var token = (document.querySelector('meta[name="token"]') || {}).content || "";
  var selecionado = null;
  var situacaoAtual = null;
  var temporizador = null;

  function $(id) { return document.getElementById(id); }
  function el(tag, classe, texto) {
    var e = document.createElement(tag);
    if (classe) e.className = classe;
    if (texto !== undefined && texto !== null) e.textContent = texto;
    return e;
  }

  function api(metodo, caminho, corpo) {
    var opcoes = { method: metodo, headers: {} };
    if (corpo !== undefined) {
      opcoes.headers["Content-Type"] = "application/json";
      opcoes.body = JSON.stringify(corpo);
    }
    return fetch(caminho, opcoes).then(function (r) {
      return r.text().then(function (t) {
        var dados = null;
        try { dados = t ? JSON.parse(t) : {}; } catch (e) { dados = null; }
        if (!r.ok) {
          throw new Error((dados && dados.erro) || "Não foi possível concluir a operação.");
        }
        return dados || {};
      });
    }, function () {
      throw new Error("Sem conexão com o painel.");
    });
  }

  /* ---------- alertas ---------- */
  function limparAlertas(tipo) {
    var c = $("alertas");
    Array.prototype.slice.call(c.children).forEach(function (a) {
      if (!tipo || a.getAttribute("data-tipo") === tipo) c.removeChild(a);
    });
  }
  function alerta(tipo, titulo, texto, aviso) {
    var c = $("alertas");
    var antigo = c.querySelector('[data-tipo="' + tipo + '"]');
    if (antigo) c.removeChild(antigo);
    var a = el("div", "alerta" + (aviso ? " alerta--aviso" : ""));
    a.setAttribute("role", "alert");
    a.setAttribute("data-tipo", tipo);
    var corpo = el("div");
    corpo.appendChild(el("span", "alerta__titulo", titulo));
    corpo.appendChild(el("p", "alerta__texto", texto));
    var fechar = el("button", "alerta__fechar", "×");
    fechar.type = "button";
    fechar.setAttribute("aria-label", "Fechar alerta");
    fechar.addEventListener("click", function () { if (a.parentNode) a.parentNode.removeChild(a); });
    a.appendChild(corpo);
    a.appendChild(fechar);
    c.appendChild(a);
  }
  function erroAcao(e) { alerta("acao", "Não foi possível concluir", e.message, false); }

  /* ---------- badge ---------- */
  function badge(situacao) {
    var b = $("badge-situacao");
    if (!situacao) { b.hidden = true; return; }
    b.hidden = false;
    b.className = "badge badge--" + (CLASSE_SITUACAO[situacao] || "neutro");
    b.textContent = ROTULO_SITUACAO[situacao] || situacao;
  }
  function badgeCartao(situacao) {
    var b = el("span", "badge badge--" + (CLASSE_SITUACAO[situacao] || "neutro"), ROTULO_SITUACAO[situacao] || situacao);
    return b;
  }

  /* ---------- lista ---------- */
  function fmtPct(p) {
    if (p === null || p === undefined) return "—";
    return String(p).replace(".", ",") + "%";
  }
  function texto(v) { return v === null || v === undefined || v === "" ? "—" : String(v); }

  function desenharLista(trabalhos) {
    var ul = $("lista-trabalhos");
    ul.textContent = "";
    $("vazio-trabalhos").hidden = trabalhos.length > 0;
    trabalhos.forEach(function (t) {
      var li = el("li");
      var b = el("button", "trabalho");
      b.type = "button";
      b.setAttribute("aria-current", t.id === selecionado ? "true" : "false");
      b.appendChild(el("span", "trabalho__nome", texto(t.nome)));
      var linha = el("span", "trabalho__linha");
      linha.appendChild(badgeCartao(t.situacao));
      linha.appendChild(el("span", null, "Fase: " + (ROTULO_FASE[t.fase] || texto(t.fase))));
      linha.appendChild(el("span", "trabalho__pct", fmtPct(t.pct)));
      linha.appendChild(el("span", null, "Atualizado em " + texto(t.atualizado)));
      b.appendChild(linha);
      b.addEventListener("click", function () { selecionar(t.id, t.nome); });
      li.appendChild(b);
      ul.appendChild(li);
    });
  }

  function listar() {
    return api("GET", "/api/trabalhos").then(function (d) {
      var lista = d.trabalhos || [];
      desenharLista(lista);
      if (selecionado) {
        var atual = lista.filter(function (t) { return t.id === selecionado; })[0];
        if (!atual) { desselecionar(); }
      }
    }).catch(function (e) { alerta("lista", "Falha ao listar trabalhos", e.message, false); });
  }

  /* ---------- seleção e progresso ---------- */
  function desselecionar() {
    selecionado = null;
    situacaoAtual = null;
    parar_timer();
    $("detalhe").hidden = true;
    badge(null);
    limparAlertas("situacao");
  }

  function selecionar(id, nome) {
    selecionado = id;
    situacaoAtual = null;
    $("detalhe").hidden = false;
    $("detalhe-nome").textContent = nome || id;
    $("confirmacao").value = "";
    atualizarBotoes();
    limparAlertas("situacao");
    limparAlertas("acao");
    carregarProgresso();
    listar();
  }

  function parar_timer() {
    if (temporizador) { clearTimeout(temporizador); temporizador = null; }
  }
  function agendar() {
    parar_timer();
    if (selecionado && (VIVAS[situacaoAtual] || situacaoAtual === null)) {
      temporizador = setTimeout(function () { carregarProgresso(); listar(); }, 2000);
    }
  }

  function preencher(campo, valor) {
    var n = document.querySelector('[data-campo="' + campo + '"]');
    if (n) n.textContent = texto(valor);
  }

  function desenharProgresso(p) {
    situacaoAtual = p.situacao;
    badge(p.situacao);
    var pct = typeof p.pct === "number" ? p.pct : 0;
    $("barra").setAttribute("aria-valuenow", String(Math.round(pct)));
    $("barra-preenchimento").style.width = Math.max(0, Math.min(100, pct)) + "%";
    preencher("fase", ROTULO_FASE[p.fase] || p.fase);
    preencher("etapa", p.etapa);
    preencher("volume", p.volume);
    preencher("ultimo", p.ultimo);
    preencher("feitos", p.total_un !== undefined && p.total_un !== null ? p.feitos_un + " / " + p.total_un : null);
    var by = p.feitos_bytes !== undefined && p.feitos_bytes !== null ? p.feitos_bytes + " / " + p.total_bytes : null;
    if (p.bytes && typeof p.bytes === "object") {
      var partes = Object.keys(p.bytes).map(function (k) { return k.replace(/_/g, " ") + ": " + p.bytes[k]; });
      if (partes.length) by = partes.join("; ");
    }
    preencher("bytes", by);
    preencher("mb_s", p.mb_s !== undefined && p.mb_s !== null ? String(p.mb_s).replace(".", ",") : null);
    preencher("un_s", p.un_s !== undefined && p.un_s !== null ? String(p.un_s).replace(".", ",") : null);
    preencher("eta", p.eta);

    var notas = $("notas");
    notas.textContent = "";
    (p.notas || []).forEach(function (n) { notas.appendChild(el("li", null, n)); });
    notas.hidden = !(p.notas && p.notas.length);

    limparAlertas("situacao");
    var c = p.contagens || {};
    if (p.situacao === "bloqueado") {
      alerta("situacao", "Trabalho bloqueado", (p.notas && p.notas[0]) || "O trabalho foi bloqueado por uma verificação de segurança. Nada foi alterado além do já registrado.", false);
    } else if (p.situacao === "concluido_com_erros" || c.erros > 0) {
      alerta("situacao", "Erros em arquivos", "Há " + (c.erros || "alguns") + " item(ns) com erro. Consulte as notas e o registro de execução.", true);
    } else if (p.situacao === "interrompido") {
      alerta("situacao", "Trabalho interrompido", "A execução terminou antes do fim. Simule novamente para retomar.", true);
    } else if (p.situacao === "parando") {
      alerta("situacao", "Parada solicitada", "O trabalho termina o item atual e então para.", true);
    }
    var espaco = (p.notas || []).filter(function (n) { return /espa[cç]o/i.test(n); })[0];
    if (espaco && p.situacao !== "bloqueado") alerta("situacao", "Espaço em disco", espaco, false);

    atualizarBotoes();
  }

  function carregarProgresso() {
    var id = selecionado;
    if (!id) return;
    api("GET", "/api/trabalhos/" + encodeURIComponent(id) + "/progresso").then(function (p) {
      if (id !== selecionado) return;
      desenharProgresso(p);
      agendar();
    }).catch(function (e) {
      if (id !== selecionado) return;
      alerta("situacao", "Falha ao ler o progresso", e.message, false);
      agendar();
    });
  }

  /* ---------- botões ---------- */
  function atualizarBotoes() {
    var viva = !!VIVAS[situacaoAtual];
    $("btn-simular").disabled = !selecionado || viva;
    $("btn-aplicar").disabled = !selecionado || viva || $("confirmacao").value !== "APLICAR";
    $("bloco-parar").hidden = !viva;
    $("btn-parar").disabled = situacaoAtual === "parando";
  }

  function corpoBase() {
    var c = { token: token };
    var fase = $("fase").value;
    if (fase) c.fase = fase;
    return c;
  }

  function acao(rota, corpo) {
    if (!selecionado) return Promise.resolve();
    limparAlertas("acao");
    return api("POST", "/api/trabalhos/" + encodeURIComponent(selecionado) + "/" + rota, corpo).then(function (r) {
      situacaoAtual = r.situacao || situacaoAtual;
      badge(situacaoAtual);
      atualizarBotoes();
      carregarProgresso();
      listar();
    }).catch(erroAcao);
  }

  $("btn-simular").addEventListener("click", function () { acao("simular", corpoBase()); });
  $("btn-aplicar").addEventListener("click", function () {
    if ($("confirmacao").value !== "APLICAR") return;
    var c = corpoBase();
    c.confirmacao = "APLICAR";
    acao("aplicar", c).then(function () { $("confirmacao").value = ""; atualizarBotoes(); });
  });
  $("btn-parar").addEventListener("click", function () { acao("parar", { token: token }); });
  $("confirmacao").addEventListener("input", atualizarBotoes);

  /* ---------- criar ---------- */
  $("form-novo").addEventListener("submit", function (ev) {
    ev.preventDefault();
    limparAlertas("acao");
    var origens = $("f-origens").value.split("\n").map(function (s) { return s.trim(); }).filter(Boolean);
    var corpo = {
      token: token,
      nome: $("f-nome").value.trim(),
      canonico: $("f-canonico").value.trim(),
      origens: origens,
      reserva: $("f-reserva").value.trim() || null
    };
    if (!corpo.nome || !corpo.canonico || !origens.length) {
      alerta("acao", "Dados incompletos", "Informe o nome, a pasta canônica e ao menos uma origem.", true);
      return;
    }
    var w = parseInt($("f-workers").value, 10);
    var l = parseInt($("f-limite").value, 10);
    if (w > 0) corpo.workers = w;
    if (l > 0) corpo.limite_ensaio = l;
    var botao = $("btn-criar");
    botao.disabled = true;
    api("POST", "/api/trabalhos", corpo).then(function (r) {
      $("form-novo").reset();
      return listar().then(function () { selecionar(r.id, r.nome || corpo.nome); });
    }).catch(erroAcao).then(function () { botao.disabled = false; });
  });

  /* ---------- início ---------- */
  atualizarBotoes();
  listar();
})();
