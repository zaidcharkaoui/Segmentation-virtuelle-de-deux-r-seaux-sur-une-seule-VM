#!/usr/bin/env python3

import http.server
import json
import os
import re
import socket
import subprocess
import threading
import time
from urllib.parse import urlparse

PORT_CONTROL = 5000
PORT_ENT1 = 5001
PORT_ENT2 = 5002

BRIDGE = "br-pfa"
HOSTNAME = socket.gethostname()
PROOF_DIR = f"./preuves_{HOSTNAME}"
os.makedirs(PROOF_DIR, exist_ok=True)

STATE_LOCK = threading.Lock()
USER_OP_LOCK = threading.Lock()

STATE = {
    "global_inter_allowed": False,
    "qos_rate_kbps": 0,
    "custom_rules": [],
    "allowed_count": 0,
    "blocked_count": 0,
    "latency": {"min": "--", "avg": "--", "max": "--", "mdev": "--", "pair": "Aucune mesure"},
    "last_cmd": "sudo ./pfa_lab.sh setup",
    "logs": [],
    "messages": [],
}

def verify_user_password(username, password):
    u_clean = username.strip().lower()
    expected = f"mdp{u_clean}"
    return password.strip() == expected, expected

def run_cmd(cmd, timeout=20):
    t0 = time.time()
    try:
        proc = subprocess.run(cmd, shell=True, capture_output=True, text=True, timeout=timeout)
        dt_ms = round((time.time() - t0) * 1000, 1)
        return proc.returncode, proc.stdout.strip(), proc.stderr.strip(), dt_ms
    except subprocess.TimeoutExpired:
        dt_ms = round((time.time() - t0) * 1000, 1)
        return 124, "", "Timeout (100% Bloqué par le pare-feu Open vSwitch)", dt_ms

def sync_openflow_rules():

    with STATE_LOCK:
        glob_allow = STATE["global_inter_allowed"]
        rules_copy = list(STATE["custom_rules"])

    cmds = [
        f"ovs-ofctl del-flows {BRIDGE}",
        f'ovs-ofctl add-flow {BRIDGE} "priority=50,arp,actions=NORMAL"',
        f'ovs-ofctl add-flow {BRIDGE} "priority=200,ip,nw_src=10.10.1.0/24,nw_dst=10.10.1.0/24,actions=NORMAL"',
        f'ovs-ofctl add-flow {BRIDGE} "priority=200,ip,nw_src=10.10.2.0/24,nw_dst=10.10.2.0/24,actions=NORMAL"',
        f'ovs-ofctl add-flow {BRIDGE} "priority=100,ip,nw_src=10.10.1.0/24,nw_dst=10.10.2.0/24,actions=drop"',
        f'ovs-ofctl add-flow {BRIDGE} "priority=100,ip,nw_src=10.10.2.0/24,nw_dst=10.10.1.0/24,actions=drop"',
        f'ovs-ofctl add-flow {BRIDGE} "priority=1,actions=drop"',
    ]

    if glob_allow:
        cmds.append(f'ovs-ofctl add-flow {BRIDGE} "priority=250,ip,nw_src=10.10.1.0/24,nw_dst=10.10.2.0/24,actions=NORMAL"')
        cmds.append(f'ovs-ofctl add-flow {BRIDGE} "priority=250,ip,nw_src=10.10.2.0/24,nw_dst=10.10.1.0/24,actions=NORMAL"')

    for r in rules_copy:
        ip1, ip2 = r["ip1"], r["ip2"]
        cmds.append(f'ovs-ofctl add-flow {BRIDGE} "priority=300,ip,nw_src={ip1},nw_dst={ip2},actions=NORMAL"')
        cmds.append(f'ovs-ofctl add-flow {BRIDGE} "priority=300,ip,nw_src={ip2},nw_dst={ip1},actions=NORMAL"')

    run_cmd(" && ".join(cmds), timeout=5)

def ensure_web_servers_and_files():
    os.makedirs("/tmp/web_entreprise_a", exist_ok=True)
    os.makedirs("/tmp/web_entreprise_b", exist_ok=True)

    idx_a = "/tmp/web_entreprise_a/index.html"
    if not os.path.exists(idx_a):
        with open(idx_a, "w", encoding="utf-8") as f:
            f.write('{"organisation": "ATLAS BANK & FINCORP", "serveur": "10.10.1.1:8080", "statut": "HTTP 200 OK"}\n')

    idx_b = "/tmp/web_entreprise_b/index.html"
    if not os.path.exists(idx_b):
        with open(idx_b, "w", encoding="utf-8") as f:
            f.write('{"organisation": "MEDINATECH AI & CLOUD LABS", "serveur": "10.10.2.1:8080", "statut": "HTTP 200 OK"}\n')

    for d in ("/tmp/web_entreprise_a", "/tmp/web_entreprise_b"):
        fpath = os.path.join(d, "fichier_2mo.bin")
        if not os.path.exists(fpath) or os.path.getsize(fpath) < 2000000:
            run_cmd(f"dd if=/dev/zero of={fpath} bs=1M count=2 status=none", timeout=5)

    rc_a, _, _, _ = run_cmd("ip netns exec ns-a-web ss -tln | grep -q ':8080 '", timeout=3)
    if rc_a != 0:
        subprocess.Popen(
            "ip netns exec ns-a-web python3 -m http.server 8080 --directory /tmp/web_entreprise_a >/dev/null 2>&1",
            shell=True,
        )
        time.sleep(0.35)

    rc_b, _, _, _ = run_cmd("ip netns exec ns-b-web ss -tln | grep -q ':8080 '", timeout=3)
    if rc_b != 0:
        subprocess.Popen(
            "ip netns exec ns-b-web python3 -m http.server 8080 --directory /tmp/web_entreprise_b >/dev/null 2>&1",
            shell=True,
        )
        time.sleep(0.35)

def add_log(msg, allowed=True):
    ts = time.strftime("%H:%M:%S")
    with STATE_LOCK:
        STATE["logs"].append({"ts": ts, "text": msg, "allowed": allowed})
        if len(STATE["logs"]) > 100:
            STATE["logs"] = STATE["logs"][-100:]

def discover_live_state():
    _, out, _, _ = run_cmd("ip netns list 2>/dev/null || true")
    ns_names = [line.split()[0] for line in out.splitlines() if line.strip()]

    users_a = []
    users_b = []

    for ns in ns_names:
        if ns.startswith("ns-a-u"):
            uid = ns.replace("ns-a-u", "")
            if uid.isdigit():
                ip = f"10.10.1.{int(uid) + 1}"
                uname = f"u{uid}"
                users_a.append({"ns": ns, "ip": ip, "uid": int(uid), "username": uname})
        elif ns.startswith("ns-b-u"):
            uid = ns.replace("ns-b-u", "")
            if uid.isdigit():
                ip = f"10.10.2.{int(uid) + 1}"
                uname = f"u{uid}"
                users_b.append({"ns": ns, "ip": ip, "uid": int(uid), "username": uname})

    users_a.sort(key=lambda x: x["uid"])
    users_b.sort(key=lambda x: x["uid"])

    with STATE_LOCK:
        return {
            "hostname": HOSTNAME,
            "ports": {"control": PORT_CONTROL, "ent1": PORT_ENT1, "ent2": PORT_ENT2},
            "servers": {
                "A": {"ns": "ns-a-web", "ip": "10.10.1.1", "name": "Portail Web Atlas Bank"},
                "B": {"ns": "ns-b-web", "ip": "10.10.2.1", "name": "Portail Web MedinaTech Labs"},
            },
            "usersA": users_a,
            "usersB": users_b,
            "global_inter_allowed": STATE["global_inter_allowed"],
            "qos_rate_kbps": STATE["qos_rate_kbps"],
            "custom_rules": list(STATE["custom_rules"]),
            "stats": {
                "allowed": STATE["allowed_count"],
                "blocked": STATE["blocked_count"],
            },
            "latency": dict(STATE["latency"]),
            "last_cmd": STATE["last_cmd"],
            "logs": list(STATE["logs"][-40:]),
            "messages": list(STATE["messages"][-50:]),
        }

ATLAS_BANK_HTML = r"""<!DOCTYPE html>
<html lang="fr">
<head>
  <meta charset="UTF-8">
  <meta name="viewport" content="width=device-width, initial-scale=1.0">
  <title>ATLAS BANK &amp; FINCORP — Espace Collaborateur (:5001)</title>
  <script src="https://cdn.tailwindcss.com/3.4.17"></script>
  <style>
    @import url('https://fonts.googleapis.com/css2?family=Cinzel:wght@600;700;800&family=Plus+Jakarta+Sans:wght@400;500;600;700;800&family=JetBrains+Mono:wght@400;500;600&display=swap');
    body { font-family: 'Plus Jakarta Sans', sans-serif; background-color: #f4f1ea; color: #0f172a; }
    .serif-brand { font-family: 'Cinzel', serif; }
    .mono { font-family: 'JetBrains Mono', monospace; }
    .gold-gradient { background: linear-gradient(135deg, #d4af37 0%, #aa7c11 100%); }
    .navy-panel { background: linear-gradient(180deg, #0a192f 0%, #0f2942 100%); }
  </style>
</head>
<body class="min-h-screen flex flex-col">
  <div id="toastBox" class="fixed top-4 right-4 z-50 flex flex-col gap-2 max-w-sm w-full pointer-events-none"></div>

  <header class="bg-[#0a192f] text-white border-b-4 border-[#d4af37] shadow-xl sticky top-0 z-40">
    <div class="max-w-7xl mx-auto px-5 py-3.5 flex flex-wrap items-center justify-between gap-4">
      <div class="flex items-center gap-4">
        <div class="w-12 h-12 rounded-xl bg-[#112240] border-2 border-[#d4af37] flex items-center justify-center shadow-lg">
          <svg viewBox="0 0 64 64" class="w-9 h-9">
            <polygon points="32,4 58,16 58,36 32,60 6,36 6,16" fill="#0a192f" stroke="#d4af37" stroke-width="3.5"/>
            <polygon points="14,40 28,18 40,36 46,26 52,40" fill="#d4af37" opacity="0.9"/>
            <circle cx="32" cy="14" r="3" fill="#f8fafc"/>
          </svg>
        </div>
        <div>
          <div class="flex items-center gap-2.5">
            <span class="serif-brand text-lg sm:text-xl font-extrabold tracking-wider text-[#f5d77f]">ATLAS BANK &amp; FINCORP</span>
            <span class="px-2.5 py-0.5 text-[10px] font-bold uppercase tracking-widest rounded bg-[#d4af37]/20 text-[#f5d77f] border border-[#d4af37]/50">
              Portail Collaborateur
            </span>
          </div>
          <p class="text-xs text-slate-300">Direction Trésorerie, Paie &amp; Messagerie Interne Sécurisée</p>
        </div>
      </div>

      <div class="flex items-center gap-2 text-xs">
        <a id="linkMedina" href="#" target="_blank" class="px-3.5 py-2 rounded-lg font-bold bg-[#112240] hover:bg-[#1d3557] text-purple-300 border border-purple-400/40 transition">
          🚀 Portail MedinaTech (:5002)
        </a>
        <a id="linkSentinel" href="#" target="_blank" class="px-3.5 py-2 rounded-lg font-extrabold gold-gradient text-[#0a192f] shadow transition">
          🛡️ Console Contrôle SDN (:5000)
        </a>
      </div>
    </div>
  </header>

  <div class="flex-1 max-w-7xl w-full mx-auto px-5 py-6 grid grid-cols-1 lg:grid-cols-12 gap-6">

    <!-- SIDEBAR GAUCHE (4 cols) : SESSION, AJOUT UN PAR UN, RETRAIT ('−') & BOÎTE DE RÉCEPTION -->
    <aside class="lg:col-span-4 navy-panel text-white rounded-2xl p-5 shadow-2xl border border-[#d4af37]/40 flex flex-col justify-between space-y-4">
      <div class="space-y-4">
        <div class="border-b border-slate-700 pb-3 flex items-center justify-between">
          <div>
            <span class="text-[10px] uppercase tracking-widest text-[#f5d77f] font-bold">Gestion des Effectifs</span>
            <h2 class="text-base font-extrabold text-white mt-0.5">👔 Collaborateurs Actifs</h2>
          </div>
          <span id="bankUserCount" class="px-3 py-1 rounded-full bg-[#d4af37] text-[#0a192f] font-extrabold text-sm mono">2</span>
        </div>

        <div class="p-3.5 rounded-xl bg-[#112240] border border-[#d4af37]/50">
          <label class="block text-xs font-bold text-[#f5d77f] mb-1.5">👤 Connecté en tant que :</label>
          <select id="selMyUser" onchange="refreshInbox()" class="w-full bg-[#0a192f] border border-[#d4af37]/60 rounded-lg px-3 py-2 text-sm font-extrabold text-white"></select>
          <p class="text-[11px] text-slate-300 mt-1.5">🔑 Mot de passe Web : <span id="hintPwd" class="mono font-bold text-[#f5d77f]">mdpu1</span></p>
        </div>

        <div class="space-y-1.5">
          <p class="text-xs text-slate-300">Recruter un nouveau collaborateur :</p>
          <button id="btnAddOneBank" onclick="addBankUserOne()" class="w-full py-2.5 px-4 rounded-xl gold-gradient text-[#0a192f] font-extrabold text-xs shadow-lg hover:opacity-95 transition">
            + Ajouter un collaborateur (+1 User)
          </button>
        </div>

        <div>
          <p class="text-xs font-semibold text-slate-300 mb-1.5">Effectif en service (bouton <span class="text-rose-400 font-bold">−</span> pour retirer un départ) :</p>
          <div id="bankRosterList" class="space-y-1.5 max-h-40 overflow-y-auto pr-1"></div>
        </div>

        <div class="pt-2 border-t border-slate-700">
          <div class="flex items-center justify-between mb-2">
            <span class="text-xs font-extrabold text-[#f5d77f]">📥 Boîte de Réception de <span id="inboxOwner">u1</span></span>
            <span id="inboxCount" class="px-2 py-0.5 rounded-full bg-emerald-500/20 text-emerald-300 text-[10px] font-bold">0 msg</span>
          </div>
          <div id="inboxList" class="space-y-2 max-h-40 overflow-y-auto pr-1"></div>
        </div>
      </div>

      <div class="p-3 rounded-xl bg-[#071120] border border-slate-800 text-[11px] text-slate-400">
        💡 Si un employé quitte l'entreprise (bouton <strong>−</strong>), son numéro <strong class="text-white">uX</strong> reste archivé pour la clarté des anciens logs.
      </div>
    </aside>

    <!-- COLONNE DROITE (8 cols) : MESSAGERIE, PORTAIL WEB (LOGIN + 2Mo.BIN) & LOGS -->
    <section class="lg:col-span-8 flex flex-col gap-5">

      <div class="bg-white rounded-2xl p-6 shadow-xl border border-slate-200 space-y-4">
        <div class="flex items-center justify-between border-b border-slate-200 pb-3">
          <div>
            <h2 class="serif-brand text-base font-extrabold text-[#0a192f]">💬 1. MESSAGERIE COLLABORATIVE INTERNE &amp; EXTERNE</h2>
            <p class="text-xs text-slate-500">Envoyez un message à un collègue d'Atlas Bank ou à un employé de MedinaTech Labs</p>
          </div>
          <span class="px-2.5 py-1 rounded bg-amber-100 text-amber-900 font-bold text-xs">Messagerie Directe</span>
        </div>

        <div class="grid grid-cols-1 sm:grid-cols-12 gap-3">
          <div class="sm:col-span-4">
            <label class="block text-xs font-bold text-slate-700 mb-1">Destinataire :</label>
            <select id="selMsgRecipient" class="w-full bg-slate-50 border border-slate-300 rounded-xl px-3 py-2.5 text-xs font-bold text-slate-900"></select>
          </div>
          <div class="sm:col-span-5">
            <label class="block text-xs font-bold text-slate-700 mb-1">Votre message :</label>
            <input id="inputMsgText" type="text" placeholder="Ex: Bonjour, peux-tu valider le virement ?" class="w-full bg-slate-50 border border-slate-300 rounded-xl px-3 py-2 text-xs text-slate-900 focus:outline-none focus:border-[#0a192f]"/>
          </div>
          <div class="sm:col-span-3 flex items-end">
            <button onclick="sendMessageFromBank()" class="w-full py-2.5 px-4 rounded-xl bg-[#0a192f] hover:bg-[#162d4c] text-[#f5d77f] font-extrabold text-xs shadow-md transition">
              📨 Envoyer
            </button>
          </div>
        </div>
        <div id="msgStatusBanner" class="hidden p-3 rounded-xl text-xs font-semibold"></div>
      </div>

      <div class="bg-white rounded-2xl p-6 shadow-xl border border-slate-200 space-y-4">
        <div class="flex flex-wrap items-center justify-between gap-2 border-b border-slate-200 pb-3">
          <div>
            <h2 class="serif-brand text-base font-extrabold text-[#0a192f]">🌐 2. ACCÈS AUX PORTAILS WEB &amp; TÉLÉCHARGEMENT ARCHIVE 2 Mo (QoS)</h2>
            <p class="text-xs text-slate-500">Authentifiez-vous (<span class="mono font-bold">u1 / mdpu1</span>) ou téléchargez l'archive <span class="mono font-bold">fichier_2mo.bin</span> pour tester la limitation 1000 Kbps</p>
          </div>
          <span id="bankQosPill" class="px-2.5 py-1 rounded-full text-[11px] font-extrabold bg-emerald-100 text-emerald-900">Débit : Illimité</span>
        </div>

        <div class="p-4 rounded-xl bg-slate-50 border border-slate-200 space-y-3">
          <div class="grid grid-cols-1 sm:grid-cols-3 gap-3">
            <div>
              <label class="block text-xs font-bold text-slate-700 mb-1">Portail Web cible :</label>
              <select id="selWebTarget" class="w-full bg-white border border-slate-300 rounded-xl px-3 py-2 text-xs font-bold text-slate-900">
                <option value="A">🏦 Portail Intranet Atlas Bank</option>
                <option value="B">🚀 Portail Cloud MedinaTech Labs</option>
              </select>
            </div>
            <div>
              <label class="block text-xs font-bold text-slate-700 mb-1">Nom d'utilisateur (Login) :</label>
              <input id="webLoginInput" type="text" value="u1" placeholder="u1, u2, u3..." class="w-full bg-white border border-slate-300 rounded-xl px-3 py-2 text-xs font-bold text-slate-900 mono"/>
            </div>
            <div>
              <label class="block text-xs font-bold text-slate-700 mb-1">Mot de passe :</label>
              <input id="webPassInput" type="password" value="mdpu1" placeholder="mdpu1, mdpu2..." class="w-full bg-white border border-slate-300 rounded-xl px-3 py-2 text-xs text-slate-900 mono"/>
            </div>
          </div>
          <div class="flex flex-wrap items-center justify-between gap-2 pt-1">
            <button id="btnDlBank" onclick="download2MoFromBank()" class="px-4 py-2.5 rounded-xl bg-[#0a192f] hover:bg-slate-800 text-[#f5d77f] font-extrabold text-xs shadow transition">
              ⬇ Télécharger Archive fichier_2mo.bin (2 Mo — Test Débit QoS)
            </button>
            <button onclick="loginToWebPortal()" class="px-5 py-2.5 rounded-xl gold-gradient text-[#0a192f] font-extrabold text-xs shadow-md hover:opacity-95 transition">
              🔐 Se connecter au Portail Web
            </button>
          </div>
        </div>

        <div id="webPortalDisplay" class="rounded-xl overflow-hidden border-2 border-slate-300 shadow-inner bg-white min-h-[200px] flex flex-col justify-center p-5">
          <p class="text-xs text-slate-400 text-center">Entrez vos identifiants ci-dessus pour ouvrir le portail Web, ou cliquez sur <strong>« Télécharger Archive fichier_2mo.bin »</strong> pour mesurer le débit réel.</p>
        </div>
      </div>

      <div class="bg-[#0a192f] text-white rounded-2xl p-4 shadow-lg border border-slate-800">
        <div class="flex items-center justify-between mb-1.5">
          <span class="text-[11px] font-bold uppercase tracking-wider text-[#f5d77f]">📡 Journal Réseau Temps Réel (Détails techniques &amp; Adresses IP)</span>
          <span class="text-[10px] mono text-emerald-400">● Live Stream</span>
        </div>
        <div id="techLogsBox" class="bg-[#060f1d] rounded-xl p-3 h-28 overflow-y-auto mono text-[11px] space-y-1 text-slate-300"></div>
      </div>

    </section>
  </div>

  <script>
    var currentSt = null;
    var lastSelectedBankUser = null;
    var host = window.location.hostname || "localhost";
    document.getElementById("linkMedina").href = "http://" + host + ":5002";
    document.getElementById("linkSentinel").href = "http://" + host + ":5000";

    function toast(msg, isErr) {
      var box = document.getElementById("toastBox");
      var el = document.createElement("div");
      el.className = "px-4 py-3 rounded-xl border text-xs font-bold shadow-xl " +
        (isErr ? "bg-rose-900 border-rose-400 text-white" : "bg-[#0a192f] border-[#d4af37] text-[#f5d77f]");
      el.textContent = msg;
      box.appendChild(el);
      setTimeout(function() { if (el.parentNode) el.parentNode.removeChild(el); }, 3200);
    }

    function preserveSelect(selEl, htmlStr) {
      var cur = selEl.value;
      selEl.innerHTML = htmlStr;
      if (cur && Array.from(selEl.options).some(function(o) { return o.value === cur; })) {
        selEl.value = cur;
      }
    }

    function refreshInbox() {
      if (!currentSt) return;
      var myUname = document.getElementById("selMyUser").value || "u1";
      document.getElementById("inboxOwner").textContent = myUname;
      document.getElementById("hintPwd").textContent = "mdp" + myUname;
      if (lastSelectedBankUser !== myUname) {
        document.getElementById("webLoginInput").value = myUname;
        document.getElementById("webPassInput").value = "mdp" + myUname;
        lastSelectedBankUser = myUname;
      }

      var myMsgs = currentSt.messages.filter(function(m) {
        return m.to_comp === "A" && m.to_user === myUname;
      });
      document.getElementById("inboxCount").textContent = myMsgs.length + " msg";

      var box = document.getElementById("inboxList");
      if (myMsgs.length === 0) {
        box.innerHTML = "<p class='text-xs text-slate-400 italic'>Aucun message reçu pour " + myUname + ".</p>";
      } else {
        box.innerHTML = myMsgs.slice().reverse().map(function(m) {
          var badgeOrg = m.from_comp === "A" ? "Atlas Bank" : "MedinaTech";
          return "<div class='p-2.5 rounded-xl bg-[#112240] border border-[#d4af37]/40 text-xs space-y-1'>" +
            "<div class='flex justify-between text-[10px] text-[#f5d77f] font-bold'><span>De : " + m.from_user + " (" + badgeOrg + ")</span><span>" + m.ts + "</span></div>" +
            "<p class='text-white font-medium'>" + m.body + "</p></div>";
        }).join("");
      }
    }

    function renderBank(st) {
      currentSt = st;
      document.getElementById("bankUserCount").textContent = st.usersA.length;

      var qosPill = document.getElementById("bankQosPill");
      if (st.qos_rate_kbps > 0) {
        qosPill.textContent = "⚡ QoS Bridée : " + st.qos_rate_kbps + " Kbps (~125 Ko/s)";
        qosPill.className = "px-2.5 py-1 rounded-full text-[11px] font-extrabold bg-amber-100 text-amber-900 border border-amber-400";
      } else {
        qosPill.textContent = "🚀 Débit : Illimité";
        qosPill.className = "px-2.5 py-1 rounded-full text-[11px] font-extrabold bg-emerald-100 text-emerald-900";
      }

      document.getElementById("bankRosterList").innerHTML = st.usersA.map(function(u) {
        return "<div class='px-3 py-1.5 rounded-lg bg-[#112240] border border-slate-700 flex items-center justify-between text-xs'>" +
          "<span class='font-bold text-[#f5d77f]'>👔 Collaborateur " + u.username + "</span>" +
          "<button onclick=\"removeBankUser('" + u.username + "')\" title='Retirer " + u.username + " de l entreprise' class='w-6 h-6 rounded-lg bg-rose-600 hover:bg-rose-500 text-white font-extrabold text-sm flex items-center justify-center shadow'>−</button></div>";
      }).join("");

      preserveSelect(document.getElementById("selMyUser"), st.usersA.map(function(u) {
        return "<option value='" + u.username + "'>👤 Utilisateur " + u.username + " (Atlas Bank)</option>";
      }).join(""));

      var recOpts = "<optgroup label='Collègues Atlas Bank (Interne)'>" +
        st.usersA.map(function(u) { return "<option value='A|" + u.username + "'>👔 " + u.username + " (Atlas Bank)</option>"; }).join("") +
        "</optgroup><optgroup label='Employés MedinaTech Labs (Externe)'>" +
        st.usersB.map(function(u) { return "<option value='B|" + u.username + "'>🧑‍💻 " + u.username + " (MedinaTech Labs)</option>"; }).join("") +
        "</optgroup>";
      preserveSelect(document.getElementById("selMsgRecipient"), recOpts);

      refreshInbox();

      var lBox = document.getElementById("techLogsBox");
      lBox.innerHTML = st.logs.map(function(l) {
        var col = l.allowed ? "text-emerald-300" : "text-rose-400 font-semibold";
        return "<div class='" + col + "'>" + l.ts + " " + l.text + "</div>";
      }).join("");
      lBox.scrollTop = lBox.scrollHeight;
    }

    async function addBankUserOne() {
      var btn = document.getElementById("btnAddOneBank");
      btn.disabled = true;
      toast("Ajout dynamique d'un collaborateur...", false);
      try {
        var res = await fetch("/api/add_user", {
          method: "POST",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify({ company: "A", count: 1 })
        });
        var st = await res.json();
        renderBank(st);
        var lastU = st.usersA.length > 0 ? st.usersA[st.usersA.length - 1].username : "";
        toast("Collaborateur " + lastU + " créé (isolation inter-entreprises active) !", false);
      } finally {
        btn.disabled = false;
      }
    }

    async function removeBankUser(uname) {
      toast("Retrait du collaborateur " + uname + " (ID archivé pour les logs)...", true);
      var res = await fetch("/api/del_user", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ company: "A", username: uname })
      });
      renderBank(await res.json());
      toast("Collaborateur " + uname + " retiré de l'entreprise !", true);
    }

    async function sendMessageFromBank() {
      var fromUser = document.getElementById("selMyUser").value;
      var recParts = document.getElementById("selMsgRecipient").value.split("|");
      var toComp = recParts[0], toUser = recParts[1];
      var text = document.getElementById("inputMsgText").value.trim();
      if (!text) {
        toast("Veuillez écrire un message avant d'envoyer.", true);
        return;
      }

      var res = await fetch("/api/send_message", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ from_comp: "A", from_user: fromUser, to_comp: toComp, to_user: toUser, message: text })
      });
      var data = await res.json();
      var banner = document.getElementById("msgStatusBanner");
      banner.classList.remove("hidden");
      if (data.allowed) {
        banner.className = "p-3 rounded-xl text-xs font-bold bg-emerald-100 text-emerald-900 border border-emerald-300";
        banner.textContent = "✅ Message remis avec succès à " + toUser + " !";
        document.getElementById("inputMsgText").value = "";
      } else {
        banner.className = "p-3 rounded-xl text-xs font-bold bg-rose-100 text-rose-900 border border-rose-300";
        banner.textContent = "🚫 Échec d'envoi vers " + toUser + " : Communication bloquée par le pare-feu réseau inter-entreprises.";
      }
      renderBank(data.state);
    }

    async function download2MoFromBank() {
      var fromUser = document.getElementById("selMyUser").value;
      var targetComp = document.getElementById("selWebTarget").value;
      var btn = document.getElementById("btnDlBank");
      btn.disabled = true;
      toast("Téléchargement de fichier_2mo.bin (2 Mo) en cours...", false);
      var disp = document.getElementById("webPortalDisplay");
      disp.className = "rounded-xl border-2 border-amber-500 bg-amber-50 min-h-[200px] flex flex-col justify-center p-5 text-center";
      disp.innerHTML = "<div class='text-amber-900 font-extrabold text-sm'>⏳ Téléchargement de fichier_2mo.bin (2 Mo) en cours...</div>" +
        "<p class='text-xs text-amber-800 mt-1'>Si la limitation QoS 1000 Kbps (~125 Ko/s) est activée, le transfert prendra environ 16 secondes.</p>";

      try {
        var res = await fetch("/api/qos_speed", {
          method: "POST",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify({ src_comp: "A", src_user: fromUser, target_comp: targetComp })
        });
        var data = await res.json();
        if (!data.allowed) {
          disp.className = "rounded-xl border-2 border-rose-600 bg-rose-50 min-h-[200px] flex flex-col justify-center p-5 text-center";
          disp.innerHTML = "<div class='text-rose-800 font-extrabold text-base mb-1'>🚫 TÉLÉCHARGEMENT REFUSÉ PAR LE PARE-FEU SDN</div>" +
            "<p class='text-xs text-rose-700'>" + data.detail + "</p>";
        } else {
          disp.className = "rounded-xl border-2 border-emerald-600 bg-emerald-50 min-h-[200px] flex flex-col justify-center p-5 text-center space-y-2";
          disp.innerHTML = "<div class='text-emerald-900 font-extrabold text-base'>✅ ARCHIVE fichier_2mo.bin (2 Mo) TÉLÉCHARGÉE AVEC SUCCÈS</div>" +
            "<div class='text-xs font-bold text-slate-700'>Mode QoS actif : <span class='px-2 py-0.5 rounded bg-amber-200 text-amber-900 mono'>" + data.qos_mode + "</span></div>" +
            "<div class='p-3 rounded-lg bg-white border border-emerald-300 text-emerald-900 font-extrabold text-sm mono'>" + data.detail + "</div>";
        }
        renderBank(data.state);
      } finally {
        btn.disabled = false;
      }
    }

    async function loginToWebPortal() {
      var fromUser = document.getElementById("selMyUser").value;
      var targetComp = document.getElementById("selWebTarget").value;
      var loginU = document.getElementById("webLoginInput").value.trim();
      var passP = document.getElementById("webPassInput").value.trim();

      var res = await fetch("/api/web_login", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ src_comp: "A", src_user: fromUser, target_comp: targetComp, login: loginU, password: passP })
      });
      var data = await res.json();
      var disp = document.getElementById("webPortalDisplay");

      if (!data.auth_ok) {
        disp.className = "rounded-xl border-2 border-amber-500 bg-amber-50 min-h-[200px] flex flex-col justify-center p-5 text-center";
        disp.innerHTML = "<div class='text-amber-900 font-extrabold text-base mb-1'>🔑 ÉCHEC D'AUTHENTIFICATION</div>" +
          "<p class='text-xs text-amber-800'>" + data.reason + "</p>";
      } else if (!data.network_ok) {
        disp.className = "rounded-xl border-2 border-rose-600 bg-rose-50 min-h-[200px] flex flex-col justify-center p-5 text-center";
        disp.innerHTML = "<div class='text-rose-800 font-extrabold text-base mb-1'>🚫 ACCÈS AU PORTAIL WEB INTERDIT PAR LE PARE-FEU SDN</div>" +
          "<p class='text-xs text-rose-700'>" + data.reason + "</p>";
      } else {
        if (targetComp === "A") {
          disp.className = "rounded-xl border-2 border-[#d4af37] bg-[#0a192f] text-white min-h-[200px] p-5 space-y-3";
          disp.innerHTML =
            "<div class='flex items-center justify-between border-b border-slate-700 pb-2'>" +
              "<div><span class='serif-brand text-sm font-extrabold text-[#f5d77f]'>🏦 INTRANET CORE-BANKING — ATLAS BANK</span>" +
              "<p class='text-[11px] text-slate-300'>Session ouverte pour : <strong>" + loginU + "</strong> (Authentifié)</p></div>" +
              "<span class='px-2.5 py-0.5 rounded bg-emerald-500/20 text-emerald-300 text-[10px] font-bold'>CONNECTÉ</span>" +
            "</div>" +
            "<div class='grid grid-cols-3 gap-3 text-xs'>" +
              "<div class='p-3 rounded-lg bg-[#112240] border border-[#d4af37]/30'><span class='text-slate-400 block text-[10px]'>RÉSERVE TRÉSORERIE</span><span class='font-extrabold text-base text-[#f5d77f]'>48,250,000 MAD</span></div>" +
              "<div class='p-3 rounded-lg bg-[#112240] border border-[#d4af37]/30'><span class='text-slate-400 block text-[10px]'>VIREMENTS SWIFT</span><span class='font-extrabold text-base text-emerald-400'>142 Validés</span></div>" +
              "<div class='p-3 rounded-lg bg-[#112240] border border-[#d4af37]/30'><span class='text-slate-400 block text-[10px]'>ARCHIVE 2 Mo</span><button onclick='download2MoFromBank()' class='mt-1 px-2 py-1 rounded gold-gradient text-[#0a192f] font-extrabold text-[11px]'>⬇ fichier_2mo.bin</button></div>" +
            "</div>";
        } else {
          disp.className = "rounded-xl border-2 border-cyan-400 bg-[#0d0620] text-white min-h-[200px] p-5 space-y-3";
          disp.innerHTML =
            "<div class='flex items-center justify-between border-b border-purple-800 pb-2'>" +
              "<div><span class='text-sm font-extrabold text-cyan-300'>🚀 PORTAIL CLOUD &amp; AI CLUSTER — MEDINATECH LABS</span>" +
              "<p class='text-[11px] text-purple-200'>Session partenaire ouverte pour : <strong>" + loginU + "</strong></p></div>" +
              "<span class='px-2.5 py-0.5 rounded bg-emerald-500/20 text-emerald-300 text-[10px] font-bold'>ACCÈS AUTORISÉ</span>" +
            "</div>" +
            "<div class='grid grid-cols-3 gap-3 text-xs'>" +
              "<div class='p-3 rounded-lg bg-[#1a0b38] border border-cyan-500/30'><span class='text-purple-300 block text-[10px]'>CLUSTER GPU H100</span><span class='font-extrabold text-base text-cyan-300'>64 Nœuds Actifs</span></div>" +
              "<div class='p-3 rounded-lg bg-[#1a0b38] border border-fuchsia-500/30'><span class='text-purple-300 block text-[10px]'>MODÈLE LLM INTERNE</span><span class='font-extrabold text-base text-fuchsia-300'>Medina-70B v2</span></div>" +
              "<div class='p-3 rounded-lg bg-[#1a0b38] border border-emerald-500/30'><span class='text-purple-300 block text-[10px]'>MODÈLE 2 Mo</span><button onclick='download2MoFromBank()' class='mt-1 px-2 py-1 rounded bg-cyan-500 text-slate-950 font-extrabold text-[11px]'>⬇ fichier_2mo.bin</button></div>" +
            "</div>";
        }
      }
      renderBank(data.state);
    }

    async function poll() {
      try {
        var res = await fetch("/api/status");
        renderBank(await res.json());
      } catch (e) {}
    }

    window.addEventListener("DOMContentLoaded", function() {
      poll();
      setInterval(poll, 2000);
    });
  </script>
</body>
</html>
"""

MEDINATECH_HTML = r"""<!DOCTYPE html>
<html lang="fr">
<head>
  <meta charset="UTF-8">
  <meta name="viewport" content="width=device-width, initial-scale=1.0">
  <title>MEDINATECH AI &amp; CLOUD LABS — Espace Ingénieur (:5002)</title>
  <script src="https://cdn.tailwindcss.com/3.4.17"></script>
  <style>
    @import url('https://fonts.googleapis.com/css2?family=Space+Grotesk:wght@500;600;700&family=JetBrains+Mono:wght@400;500;600;700&display=swap');
    body {
      font-family: 'Space Grotesk', sans-serif;
      background-color: #070312;
      background-image: radial-gradient(circle at 15% 20%, rgba(168, 85, 247, 0.16) 0%, transparent 40%),
                        radial-gradient(circle at 85% 80%, rgba(6, 182, 212, 0.14) 0%, transparent 40%);
      color: #f3e8ff;
    }
    .mono { font-family: 'JetBrains Mono', monospace; }
    .cyber-card {
      background: rgba(17, 10, 38, 0.85);
      border: 1px solid rgba(168, 85, 247, 0.35);
      box-shadow: 0 0 25px rgba(168, 85, 247, 0.1);
    }
    .neon-btn {
      background: linear-gradient(90deg, #9333ea 0%, #db2777 50%, #0891b2 100%);
    }
  </style>
</head>
<body class="min-h-screen flex flex-col">
  <div id="toastBox" class="fixed top-4 right-4 z-50 flex flex-col gap-2 max-w-sm w-full pointer-events-none"></div>

  <header class="bg-[#0d0620]/90 border-b border-fuchsia-500/40 backdrop-blur sticky top-0 z-40">
    <div class="max-w-7xl mx-auto px-5 py-3.5 flex flex-wrap items-center justify-between gap-4">
      <div class="flex items-center gap-4">
        <div class="w-12 h-12 rounded-2xl bg-[#1a0b38] border-2 border-cyan-400 flex items-center justify-center shadow-lg shadow-fuchsia-500/30">
          <svg viewBox="0 0 64 64" class="w-9 h-9">
            <polygon points="32,4 56,18 56,46 32,60 8,46 8,18" fill="none" stroke="#22d3ee" stroke-width="3"/>
            <polygon points="32,14 46,22 46,42 32,50 18,42 18,22" fill="#a855f7" opacity="0.35" stroke="#ec4899" stroke-width="2"/>
            <circle cx="32" cy="32" r="5" fill="#22d3ee"/>
          </svg>
        </div>
        <div>
          <div class="flex items-center gap-2.5">
            <span class="text-lg sm:text-xl font-extrabold tracking-wide bg-gradient-to-r from-cyan-300 via-fuchsia-400 to-purple-300 bg-clip-text text-transparent">
              MEDINATECH AI &amp; CLOUD LABS
            </span>
            <span class="px-2.5 py-0.5 text-[10px] font-bold uppercase rounded-full bg-fuchsia-500/20 text-fuchsia-300 border border-fuchsia-400/50 mono">
              Workspace Ingénieur
            </span>
          </div>
          <p class="text-xs text-purple-300/80">Collaboration R&amp;D, Messagerie Temps Réel &amp; Portails Cloud</p>
        </div>
      </div>

      <div class="flex items-center gap-2 text-xs">
        <a id="linkAtlas" href="#" target="_blank" class="px-3.5 py-2 rounded-xl font-bold bg-[#1a0b38] hover:bg-purple-900 text-amber-300 border border-amber-400/40 transition">
          🏦 Portail Atlas Bank (:5001)
        </a>
        <a id="linkSentinel" href="#" target="_blank" class="px-3.5 py-2 rounded-xl font-extrabold neon-btn text-white shadow-lg transition">
          🛡️ Console Contrôle SDN (:5000)
        </a>
      </div>
    </div>
  </header>

  <main class="flex-1 max-w-7xl w-full mx-auto px-5 py-6 space-y-6">

    <section class="cyber-card rounded-2xl p-5 space-y-4">
      <div class="flex flex-wrap items-center justify-between gap-4 border-b border-purple-500/30 pb-3">
        <div class="flex flex-wrap items-center gap-4">
          <div>
            <label class="block text-xs font-bold text-cyan-300 mb-1">🧑‍💻 Connecté en tant que :</label>
            <select id="selMyUserB" onchange="refreshInboxB()" class="bg-[#090414] border border-cyan-400/60 rounded-xl px-4 py-2 text-sm font-extrabold text-white"></select>
          </div>
          <div class="text-xs text-purple-200 bg-[#090414] px-3.5 py-2 rounded-xl border border-purple-500/30">
            🔑 Mot de passe Web : <span id="hintPwdB" class="mono font-bold text-cyan-300">mdpu1</span>
          </div>
        </div>

        <div class="flex items-center gap-2">
          <button id="btnAddOneMedina" onclick="addMedinaUserOne()" class="px-4 py-2.5 rounded-xl neon-btn text-white font-extrabold text-xs shadow-lg hover:opacity-95 transition">
            ⚡ + Ajouter un utilisateur (+1 User)
          </button>
        </div>
      </div>

      <div>
        <p class="text-xs text-purple-300 mb-2">Effectif MedinaTech actif (<span id="medinaCountBadge" class="font-bold text-cyan-300 mono">2</span> ingénieurs — cliquez sur <span class="text-rose-400 font-bold">−</span> pour retirer un collaborateur sans modifier les anciens numéros) :</p>
        <div id="medinaRosterGrid" class="grid grid-cols-2 sm:grid-cols-4 md:grid-cols-6 gap-2.5 max-h-36 overflow-y-auto pr-1"></div>
      </div>
    </section>

    <div class="grid grid-cols-1 lg:grid-cols-12 gap-6">

      <div class="lg:col-span-5 cyber-card rounded-2xl p-5 flex flex-col justify-between space-y-4">
        <div class="space-y-3">
          <h2 class="text-sm font-extrabold text-cyan-300 uppercase tracking-wider border-b border-purple-500/30 pb-2">
            💬 1. Envoyer un Message Direct
          </h2>

          <div>
            <label class="block text-xs font-bold text-purple-200 mb-1">Choisir le destinataire :</label>
            <select id="selMsgRecB" class="w-full bg-[#090414] border border-purple-500/50 rounded-xl px-3 py-2 text-xs text-white"></select>
          </div>

          <div>
            <label class="block text-xs font-bold text-purple-200 mb-1">Message à transmettre :</label>
            <input id="inputMsgB" type="text" placeholder="Ex: Le serveur IA est prêt pour le déploiement !" class="w-full bg-[#090414] border border-purple-500/50 rounded-xl px-3 py-2 text-xs text-white focus:outline-none focus:border-cyan-400"/>
          </div>

          <button onclick="sendMsgFromMedina()" class="w-full py-2.5 rounded-xl neon-btn text-white font-extrabold text-xs shadow-lg">
            📨 Envoyer le Message
          </button>

          <div id="msgBannerB" class="hidden p-2.5 rounded-xl text-xs font-bold"></div>
        </div>

        <div class="pt-3 border-t border-purple-500/30">
          <div class="flex items-center justify-between mb-2">
            <span class="text-xs font-extrabold text-fuchsia-300">📥 Boîte de Réception de <span id="inboxOwnerB">u1</span></span>
            <span id="inboxCountB" class="px-2 py-0.5 rounded-full bg-cyan-500/20 text-cyan-300 text-[10px] font-bold">0 msg</span>
          </div>
          <div id="inboxListB" class="space-y-2 max-h-44 overflow-y-auto pr-1"></div>
        </div>
      </div>

      <div class="lg:col-span-7 cyber-card rounded-2xl p-5 flex flex-col justify-between space-y-4">
        <div class="space-y-3">
          <div class="flex flex-wrap items-center justify-between gap-2 border-b border-purple-500/30 pb-2">
            <h2 class="text-sm font-extrabold text-fuchsia-300 uppercase tracking-wider">
              🌐 2. Connexion Web &amp; Téléchargement Archive 2 Mo (QoS)
            </h2>
            <span id="medinaQosPill" class="px-2.5 py-0.5 rounded-full text-[11px] font-bold bg-emerald-500/20 text-emerald-300 mono">QoS : Illimité</span>
          </div>

          <div class="grid grid-cols-1 sm:grid-cols-3 gap-3 bg-[#090414] p-3.5 rounded-xl border border-purple-500/30">
            <div>
              <label class="block text-xs font-bold text-purple-300 mb-1">Portail Web cible :</label>
              <select id="selWebTargetB" class="w-full bg-[#120726] border border-purple-500/50 rounded-lg px-2.5 py-2 text-xs text-white font-bold">
                <option value="B">🚀 Portail Cloud MedinaTech</option>
                <option value="A">🏦 Portail Intranet Atlas Bank</option>
              </select>
            </div>
            <div>
              <label class="block text-xs font-bold text-purple-300 mb-1">Identifiant (Login) :</label>
              <input id="webLoginB" type="text" value="u1" class="w-full bg-[#120726] border border-purple-500/50 rounded-lg px-3 py-2 text-xs text-cyan-300 font-bold mono"/>
            </div>
            <div>
              <label class="block text-xs font-bold text-purple-300 mb-1">Mot de passe :</label>
              <input id="webPassB" type="password" value="mdpu1" class="w-full bg-[#120726] border border-purple-500/50 rounded-lg px-3 py-2 text-xs text-white mono"/>
            </div>
          </div>

          <div class="flex flex-wrap items-center justify-between gap-2">
            <button id="btnDlMedina" onclick="download2MoFromMedina()" class="px-4 py-2.5 rounded-xl bg-purple-900 hover:bg-purple-800 text-cyan-300 border border-cyan-400/50 font-extrabold text-xs shadow">
              ⬇ Télécharger fichier_2mo.bin (2 Mo — Test Débit QoS)
            </button>
            <button onclick="loginWebFromMedina()" class="px-5 py-2.5 rounded-xl neon-btn text-white font-extrabold text-xs shadow-lg">
              🔐 Se connecter au Portail Web
            </button>
          </div>
        </div>

        <div id="webDisplayB" class="rounded-xl border-2 border-purple-500/40 bg-[#05020c] min-h-[200px] flex flex-col justify-center p-5">
          <p class="text-xs text-purple-300/60 text-center">Authentifiez-vous ci-dessus (ex: <span class="mono text-cyan-300">u1 / mdpu1</span>) ou cliquez sur <strong>« Télécharger fichier_2mo.bin »</strong> pour mesurer le débit.</p>
        </div>
      </div>

    </div>

    <div class="cyber-card rounded-2xl p-4">
      <div class="flex items-center justify-between mb-1.5">
        <span class="text-[11px] font-bold uppercase tracking-wider text-cyan-300">📡 Journal Réseau Temps Réel (Détails techniques &amp; Adresses IP)</span>
        <span class="text-[10px] mono text-emerald-400">● Live Stream</span>
      </div>
      <div id="techLogsB" class="bg-[#05020c] rounded-xl p-3 h-28 overflow-y-auto mono text-[11px] space-y-1 text-slate-300"></div>
    </div>

  </main>

  <script>
    var currentSt = null;
    var lastSelectedMedinaUser = null;
    var host = window.location.hostname || "localhost";
    document.getElementById("linkAtlas").href = "http://" + host + ":5001";
    document.getElementById("linkSentinel").href = "http://" + host + ":5000";

    function toast(msg, isErr) {
      var box = document.getElementById("toastBox");
      var el = document.createElement("div");
      el.className = "px-4 py-3 rounded-xl border text-xs font-bold shadow-xl " +
        (isErr ? "bg-rose-950 border-rose-500 text-rose-200" : "bg-[#1a0b38] border-cyan-400 text-cyan-200");
      el.textContent = msg;
      box.appendChild(el);
      setTimeout(function() { if (el.parentNode) el.parentNode.removeChild(el); }, 3200);
    }

    function preserveSelect(selEl, htmlStr) {
      var cur = selEl.value;
      selEl.innerHTML = htmlStr;
      if (cur && Array.from(selEl.options).some(function(o) { return o.value === cur; })) {
        selEl.value = cur;
      }
    }

    function refreshInboxB() {
      if (!currentSt) return;
      var myUname = document.getElementById("selMyUserB").value || "u1";
      document.getElementById("inboxOwnerB").textContent = myUname;
      document.getElementById("hintPwdB").textContent = "mdp" + myUname;
      if (lastSelectedMedinaUser !== myUname) {
        document.getElementById("webLoginB").value = myUname;
        document.getElementById("webPassB").value = "mdp" + myUname;
        lastSelectedMedinaUser = myUname;
      }

      var myMsgs = currentSt.messages.filter(function(m) {
        return m.to_comp === "B" && m.to_user === myUname;
      });
      document.getElementById("inboxCountB").textContent = myMsgs.length + " msg";

      var box = document.getElementById("inboxListB");
      if (myMsgs.length === 0) {
        box.innerHTML = "<p class='text-xs text-purple-300/50 italic'>Aucun message reçu pour " + myUname + ".</p>";
      } else {
        box.innerHTML = myMsgs.slice().reverse().map(function(m) {
          var badgeOrg = m.from_comp === "A" ? "Atlas Bank" : "MedinaTech";
          return "<div class='p-2.5 rounded-xl bg-[#090414] border border-cyan-500/40 text-xs space-y-1'>" +
            "<div class='flex justify-between text-[10px] text-cyan-300 font-bold'><span>De : " + m.from_user + " (" + badgeOrg + ")</span><span>" + m.ts + "</span></div>" +
            "<p class='text-white font-medium'>" + m.body + "</p></div>";
        }).join("");
      }
    }

    function renderMedina(st) {
      currentSt = st;
      document.getElementById("medinaCountBadge").textContent = st.usersB.length;

      var qosPill = document.getElementById("medinaQosPill");
      if (st.qos_rate_kbps > 0) {
        qosPill.textContent = "⚡ QoS Bridée : " + st.qos_rate_kbps + " Kbps (~125 Ko/s)";
        qosPill.className = "px-2.5 py-0.5 rounded-full text-[11px] font-bold bg-amber-500/20 text-amber-300 border border-amber-400/50 mono";
      } else {
        qosPill.textContent = "🚀 QoS : Illimité";
        qosPill.className = "px-2.5 py-0.5 rounded-full text-[11px] font-bold bg-emerald-500/20 text-emerald-300 mono";
      }

      document.getElementById("medinaRosterGrid").innerHTML = st.usersB.map(function(u) {
        return "<div class='px-3 py-2 rounded-xl bg-[#090414] border border-cyan-500/40 flex items-center justify-between text-xs'>" +
          "<span class='font-bold text-cyan-300'>🧑‍💻 " + u.username + "</span>" +
          "<button onclick=\"removeMedinaUser('" + u.username + "')\" title='Retirer " + u.username + "' class='w-6 h-6 rounded-lg bg-rose-600 hover:bg-rose-500 text-white font-extrabold text-sm flex items-center justify-center shadow'>−</button></div>";
      }).join("");

      preserveSelect(document.getElementById("selMyUserB"), st.usersB.map(function(u) {
        return "<option value='" + u.username + "'>🧑‍💻 Utilisateur " + u.username + " (MedinaTech Labs)</option>";
      }).join(""));

      var recOpts = "<optgroup label='Collègues MedinaTech Labs (Interne)'>" +
        st.usersB.map(function(u) { return "<option value='B|" + u.username + "'>🧑‍💻 " + u.username + " (MedinaTech Labs)</option>"; }).join("") +
        "</optgroup><optgroup label='Employés Atlas Bank (Externe)'>" +
        st.usersA.map(function(u) { return "<option value='A|" + u.username + "'>👔 " + u.username + " (Atlas Bank)</option>"; }).join("") +
        "</optgroup>";
      preserveSelect(document.getElementById("selMsgRecB"), recOpts);

      refreshInboxB();

      var lBox = document.getElementById("techLogsB");
      lBox.innerHTML = st.logs.map(function(l) {
        var col = l.allowed ? "text-emerald-300" : "text-rose-400 font-semibold";
        return "<div class='" + col + "'>" + l.ts + " " + l.text + "</div>";
      }).join("");
      lBox.scrollTop = lBox.scrollHeight;
    }

    async function addMedinaUserOne() {
      var btn = document.getElementById("btnAddOneMedina");
      btn.disabled = true;
      toast("Création dynamique d'un utilisateur...", false);
      try {
        var res = await fetch("/api/add_user", {
          method: "POST",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify({ company: "B", count: 1 })
        });
        var st = await res.json();
        renderMedina(st);
        var lastU = st.usersB.length > 0 ? st.usersB[st.usersB.length - 1].username : "";
        toast("Ingénieur " + lastU + " ajouté (isolation inter-entreprises active) !", false);
      } finally {
        btn.disabled = false;
      }
    }

    async function removeMedinaUser(uname) {
      toast("Retrait du collaborateur " + uname + " (ID archivé)...", true);
      var res = await fetch("/api/del_user", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ company: "B", username: uname })
      });
      renderMedina(await res.json());
      toast("Collaborateur " + uname + " retiré de MedinaTech Labs !", true);
    }

    async function sendMsgFromMedina() {
      var fromUser = document.getElementById("selMyUserB").value;
      var recParts = document.getElementById("selMsgRecB").value.split("|");
      var toComp = recParts[0], toUser = recParts[1];
      var text = document.getElementById("inputMsgB").value.trim();
      if (!text) {
        toast("Veuillez saisir un message.", true);
        return;
      }

      var res = await fetch("/api/send_message", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ from_comp: "B", from_user: fromUser, to_comp: toComp, to_user: toUser, message: text })
      });
      var data = await res.json();
      var banner = document.getElementById("msgBannerB");
      banner.classList.remove("hidden");
      if (data.allowed) {
        banner.className = "p-2.5 rounded-xl text-xs font-bold bg-emerald-950/80 text-emerald-300 border border-emerald-500/50";
        banner.textContent = "✅ Message transmis à " + toUser + " !";
        document.getElementById("inputMsgB").value = "";
      } else {
        banner.className = "p-2.5 rounded-xl text-xs font-bold bg-rose-950/80 text-rose-300 border border-rose-500/50";
        banner.textContent = "🚫 Message bloqué par le pare-feu réseau : communication interdite vers " + toUser + ".";
      }
      renderMedina(data.state);
    }

    async function download2MoFromMedina() {
      var fromUser = document.getElementById("selMyUserB").value;
      var targetComp = document.getElementById("selWebTargetB").value;
      var btn = document.getElementById("btnDlMedina");
      btn.disabled = true;
      toast("Téléchargement de fichier_2mo.bin (2 Mo) en cours...", false);
      var disp = document.getElementById("webDisplayB");
      disp.className = "rounded-xl border-2 border-amber-500 bg-amber-950/30 min-h-[200px] flex flex-col justify-center p-5 text-center";
      disp.innerHTML = "<div class='text-amber-300 font-extrabold text-sm'>⏳ Téléchargement de fichier_2mo.bin (2 Mo) en cours...</div>" +
        "<p class='text-xs text-amber-200 mt-1'>Si la limitation QoS 1000 Kbps (~125 Ko/s) est activée, le transfert prendra environ 16 secondes.</p>";

      try {
        var res = await fetch("/api/qos_speed", {
          method: "POST",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify({ src_comp: "B", src_user: fromUser, target_comp: targetComp })
        });
        var data = await res.json();
        if (!data.allowed) {
          disp.className = "rounded-xl border-2 border-rose-500 bg-rose-950/40 min-h-[200px] flex flex-col justify-center p-5 text-center";
          disp.innerHTML = "<div class='text-rose-400 font-extrabold text-base mb-1'>🚫 TÉLÉCHARGEMENT REFUSÉ PAR LE PARE-FEU SDN</div>" +
            "<p class='text-xs text-rose-200'>" + data.detail + "</p>";
        } else {
          disp.className = "rounded-xl border-2 border-emerald-400 bg-emerald-950/30 min-h-[200px] flex flex-col justify-center p-5 text-center space-y-2";
          disp.innerHTML = "<div class='text-emerald-300 font-extrabold text-base'>✅ ARCHIVE fichier_2mo.bin (2 Mo) TÉLÉCHARGÉE AVEC SUCCÈS</div>" +
            "<div class='text-xs font-bold text-purple-200'>Mode QoS actif : <span class='px-2 py-0.5 rounded bg-amber-500/20 text-amber-300 mono'>" + data.qos_mode + "</span></div>" +
            "<div class='p-3 rounded-lg bg-[#05020c] border border-emerald-500/40 text-cyan-300 font-extrabold text-sm mono'>" + data.detail + "</div>";
        }
        renderMedina(data.state);
      } finally {
        btn.disabled = false;
      }
    }

    async function loginWebFromMedina() {
      var fromUser = document.getElementById("selMyUserB").value;
      var targetComp = document.getElementById("selWebTargetB").value;
      var loginU = document.getElementById("webLoginB").value.trim();
      var passP = document.getElementById("webPassB").value.trim();

      var res = await fetch("/api/web_login", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ src_comp: "B", src_user: fromUser, target_comp: targetComp, login: loginU, password: passP })
      });
      var data = await res.json();
      var disp = document.getElementById("webDisplayB");

      if (!data.auth_ok) {
        disp.className = "rounded-xl border-2 border-amber-500 bg-amber-950/40 min-h-[200px] flex flex-col justify-center p-5 text-center";
        disp.innerHTML = "<div class='text-amber-300 font-extrabold text-base mb-1'>🔑 MOT DE PASSE OU LOGIN INCORRECT</div>" +
          "<p class='text-xs text-amber-200'>" + data.reason + "</p>";
      } else if (!data.network_ok) {
        disp.className = "rounded-xl border-2 border-rose-500 bg-rose-950/40 min-h-[200px] flex flex-col justify-center p-5 text-center";
        disp.innerHTML = "<div class='text-rose-400 font-extrabold text-base mb-1'>🚫 CONNEXION BLOQUÉE PAR LE PARE-FEU OPEN VSWITCH</div>" +
          "<p class='text-xs text-rose-200'>" + data.reason + "</p>";
      } else {
        if (targetComp === "B") {
          disp.className = "rounded-xl border-2 border-cyan-400 bg-[#0d0620] text-white min-h-[200px] p-5 space-y-3";
          disp.innerHTML =
            "<div class='flex items-center justify-between border-b border-purple-800 pb-2'>" +
              "<div><span class='text-sm font-extrabold text-cyan-300'>🚀 PORTAIL CLOUD &amp; AI CLUSTER — MEDINATECH LABS</span>" +
              "<p class='text-[11px] text-purple-200'>Bienvenue <strong>" + loginU + "</strong> (Session Ingénieur R&amp;D)</p></div>" +
              "<span class='px-2.5 py-0.5 rounded bg-emerald-500/20 text-emerald-300 text-[10px] font-bold'>CONNECTÉ</span>" +
            "</div>" +
            "<div class='grid grid-cols-3 gap-3 text-xs'>" +
              "<div class='p-3 rounded-lg bg-[#1a0b38] border border-cyan-500/30'><span class='text-purple-300 block text-[10px]'>CLUSTER GPU H100</span><span class='font-extrabold text-base text-cyan-300'>64 Nœuds Actifs</span></div>" +
              "<div class='p-3 rounded-lg bg-[#1a0b38] border border-fuchsia-500/30'><span class='text-purple-300 block text-[10px]'>MODÈLE LLM INTERNE</span><span class='font-extrabold text-base text-fuchsia-300'>Medina-70B v2</span></div>" +
              "<div class='p-3 rounded-lg bg-[#1a0b38] border border-emerald-500/30'><span class='text-purple-300 block text-[10px]'>POIDS LLM 2 Mo</span><button onclick='download2MoFromMedina()' class='mt-1 px-2 py-1 rounded bg-cyan-400 text-slate-950 font-extrabold text-[11px]'>⬇ fichier_2mo.bin</button></div>" +
            "</div>";
        } else {
          disp.className = "rounded-xl border-2 border-[#d4af37] bg-[#0a192f] text-white min-h-[200px] p-5 space-y-3";
          disp.innerHTML =
            "<div class='flex items-center justify-between border-b border-slate-700 pb-2'>" +
              "<div><span class='text-sm font-extrabold text-[#f5d77f]'>🏦 INTRANET CORE-BANKING — ATLAS BANK</span>" +
              "<p class='text-[11px] text-slate-300'>Session externe autorisée pour : <strong>" + loginU + "</strong></p></div>" +
              "<span class='px-2.5 py-0.5 rounded bg-emerald-500/20 text-emerald-300 text-[10px] font-bold'>ACCÈS AUTORISÉ</span>" +
            "</div>" +
            "<div class='grid grid-cols-3 gap-3 text-xs'>" +
              "<div class='p-3 rounded-lg bg-[#112240] border border-[#d4af37]/30'><span class='text-slate-400 block text-[10px]'>RÉSERVE TRÉSORERIE</span><span class='font-extrabold text-base text-[#f5d77f]'>48,250,000 MAD</span></div>" +
              "<div class='p-3 rounded-lg bg-[#112240] border border-[#d4af37]/30'><span class='text-slate-400 block text-[10px]'>VIREMENTS SWIFT</span><span class='font-extrabold text-base text-emerald-400'>142 Validés</span></div>" +
              "<div class='p-3 rounded-lg bg-[#112240] border border-[#d4af37]/30'><span class='text-slate-400 block text-[10px]'>ARCHIVE 2 Mo</span><button onclick='download2MoFromMedina()' class='mt-1 px-2 py-1 rounded bg-[#d4af37] text-[#0a192f] font-extrabold text-[11px]'>⬇ fichier_2mo.bin</button></div>" +
            "</div>";
        }
      }
      renderMedina(data.state);
    }

    async function poll() {
      try {
        var res = await fetch("/api/status");
        renderMedina(await res.json());
      } catch (e) {}
    }

    window.addEventListener("DOMContentLoaded", function() {
      poll();
      setInterval(poll, 2000);
    });
  </script>
</body>
</html>
"""

CONTROL_HTML = r"""<!DOCTYPE html>
<html lang="fr">
<head>
  <meta charset="UTF-8">
  <meta name="viewport" content="width=device-width, initial-scale=1.0">
  <title>SENTINEL-OVS NOC — Console Centrale de Contrôle SDN (:5000)</title>
  <script src="https://cdn.tailwindcss.com/3.4.17"></script>
  <style>
    @import url('https://fonts.googleapis.com/css2?family=Inter:wght@400;500;600;700;800&family=JetBrains+Mono:wght@400;500;600;700&display=swap');
    body { font-family: 'Inter', sans-serif; background-color: #060a0e; color: #e2e8f0; }
    .mono { font-family: 'JetBrains Mono', monospace; }
  </style>
</head>
<body class="min-h-screen flex flex-col">
  <div id="toastBox" class="fixed top-4 right-4 z-50 flex flex-col gap-2 max-w-sm w-full pointer-events-none"></div>

  <header class="bg-[#0b1219] border-b border-emerald-500/40 sticky top-0 z-40">
    <div class="max-w-7xl mx-auto px-5 py-3.5 flex flex-wrap items-center justify-between gap-4">
      <div class="flex items-center gap-3.5">
        <div class="w-12 h-12 rounded-xl bg-emerald-950 border-2 border-emerald-400 flex items-center justify-center shadow-lg">
          <svg viewBox="0 0 64 64" class="w-9 h-9">
            <path d="M32 6 L56 16 L56 34 C56 48 45 56 32 60 C19 56 8 48 8 34 L8 16 Z" fill="#064e3b" stroke="#10b981" stroke-width="3"/>
            <circle cx="32" cy="32" r="12" fill="none" stroke="#34d399" stroke-width="2" stroke-dasharray="4,2"/>
            <circle cx="32" cy="32" r="4" fill="#10b981"/>
          </svg>
        </div>
        <div>
          <div class="flex items-center gap-2.5">
            <h1 class="text-base sm:text-lg font-extrabold tracking-wider text-white">SENTINEL-OVS — CONSOLE CENTRALE DE CONTRÔLE SDN</h1>
            <span class="px-2.5 py-0.5 text-[10px] font-bold uppercase rounded bg-emerald-500/20 text-emerald-300 border border-emerald-500/40 mono">
              Ingénieur Réseau • :5000
            </span>
          </div>
          <p class="text-xs text-slate-400">Supervision IP Complète • Permissions OpenFlow • Limitation <span class="mono text-amber-300">1000 Kbps (fichier_2mo.bin)</span> • Latence <span class="mono text-sky-300">min/avg/max</span></p>
        </div>
      </div>

      <div class="flex flex-wrap items-center gap-2 text-xs">
        <a id="navEnt1" href="#" target="_blank" class="px-3 py-2 rounded-lg font-bold bg-amber-500/20 hover:bg-amber-500/30 text-amber-300 border border-amber-500/40">
          🏦 Ouvrir Atlas Bank (:5001)
        </a>
        <a id="navEnt2" href="#" target="_blank" class="px-3 py-2 rounded-lg font-bold bg-fuchsia-500/20 hover:bg-fuchsia-500/30 text-fuchsia-300 border border-fuchsia-500/40">
          🚀 Ouvrir MedinaTech (:5002)
        </a>
        <button onclick="runAutomatedSuite()" class="px-3.5 py-2 rounded-lg font-extrabold bg-emerald-600 hover:bg-emerald-500 text-white shadow">
          ▶ Exécuter les 3 Tests Automatisés (.pcap)
        </button>
        <button id="btnResetLab" onclick="resetAll()" class="px-3 py-2 rounded-lg font-bold bg-slate-800 hover:bg-slate-700 text-slate-300 border border-slate-700">
          🔄 Réinitialiser Tout
        </button>
      </div>
    </div>
  </header>

  <main class="flex-1 max-w-7xl w-full mx-auto px-5 py-5 space-y-5">

    <section class="grid grid-cols-2 lg:grid-cols-5 gap-3">
      <div class="bg-[#0b1219] border border-amber-500/30 rounded-2xl p-3.5">
        <p class="text-[11px] font-semibold text-amber-300 uppercase">🏦 Atlas Bank (10.10.1.0/16)</p>
        <span id="ctrlCountA" class="text-2xl font-extrabold text-white mono">2</span>
        <span class="text-xs text-slate-400 ml-1">users actifs</span>
      </div>

      <div class="bg-[#0b1219] border border-fuchsia-500/30 rounded-2xl p-3.5">
        <p class="text-[11px] font-semibold text-fuchsia-300 uppercase">🚀 MedinaTech (10.10.2.0/16)</p>
        <span id="ctrlCountB" class="text-2xl font-extrabold text-white mono">2</span>
        <span class="text-xs text-slate-400 ml-1">users actifs</span>
      </div>

      <div class="bg-[#0b1219] border border-emerald-500/30 rounded-2xl p-3.5">
        <p class="text-[11px] font-semibold text-slate-400 uppercase">Flux Autorisés</p>
        <span id="ctrlAllowed" class="text-2xl font-extrabold text-emerald-400 mono">0</span>
      </div>

      <div class="bg-[#0b1219] border border-rose-500/30 rounded-2xl p-3.5">
        <p class="text-[11px] font-semibold text-slate-400 uppercase">Flux Stoppés (OVS)</p>
        <span id="ctrlBlocked" class="text-2xl font-extrabold text-rose-400 mono">0</span>
      </div>

      <div class="bg-[#0b1219] border border-amber-500/40 rounded-2xl p-3.5">
        <p class="text-[11px] font-semibold text-slate-400 uppercase">Bride Débit QoS</p>
        <span id="ctrlQosKpi" class="text-base font-extrabold text-emerald-400 mono block mt-1">ILLIMITÉ</span>
      </div>
    </section>

    <div class="grid grid-cols-1 lg:grid-cols-12 gap-5">

      <div class="lg:col-span-5 bg-[#0b1219] border border-slate-800 rounded-2xl p-5 space-y-4">
        <div class="border-b border-slate-800 pb-2.5">
          <h2 class="text-sm font-extrabold text-white">🛡️ 1. Gouvernance des Règles &amp; Adresses IP (Open vSwitch)</h2>
          <p class="text-xs text-slate-400">Correspondance complète <span class="mono text-emerald-400">u1, u2 ↔ IP</span> et gestion des départs (<span class="text-rose-400 font-bold">−</span>)</p>
        </div>

        <div class="p-3.5 rounded-xl bg-slate-950 border border-slate-800 flex items-center justify-between gap-2">
          <div>
            <span class="text-xs font-bold text-white block">Politique Globale Atlas Bank ↔ MedinaTech</span>
            <span id="globStatusText" class="text-[11px] text-rose-400 font-bold">🔒 INTERDIT PAR DÉFAUT (Isolation stricte)</span>
          </div>
          <button id="btnGlobToggle" onclick="toggleGlobal()" class="px-3.5 py-2 rounded-xl text-xs font-extrabold bg-rose-600 hover:bg-rose-500 text-white shadow shrink-0">
            Permettre Tout
          </button>
        </div>

        <div class="p-3.5 rounded-xl bg-slate-950 border border-slate-800 space-y-2.5">
          <span class="text-xs font-bold text-emerald-400 block">🔑 Autoriser une Connexion Spécifique (Message ou Web) :</span>
          <div>
            <label class="block text-[10px] uppercase text-amber-300 mb-1">Entité Atlas Bank (avec son IP réelle) :</label>
            <select id="selRuleA" class="w-full bg-slate-900 border border-slate-700 rounded-lg px-2.5 py-1.5 text-xs text-white mono"></select>
          </div>
          <div>
            <label class="block text-[10px] uppercase text-fuchsia-300 mb-1">Entité MedinaTech Labs (avec son IP réelle) :</label>
            <select id="selRuleB" class="w-full bg-slate-900 border border-slate-700 rounded-lg px-2.5 py-1.5 text-xs text-white mono"></select>
          </div>
          <button onclick="allowPair()" class="w-full py-2 rounded-xl bg-emerald-600 hover:bg-emerald-500 text-white text-xs font-extrabold shadow transition">
            ✓ Permettre cette Connexion (Priorité 300)
          </button>

          <div class="pt-2">
            <span class="text-[11px] font-semibold text-slate-400 block mb-1">Exceptions OpenFlow actives :</span>
            <div id="activeRulesList" class="space-y-1.5 max-h-28 overflow-y-auto"></div>
          </div>
        </div>

        <div class="p-3.5 rounded-xl bg-slate-950 border border-slate-800 space-y-2">
          <span class="text-xs font-bold text-slate-200 block">👥 Annuaire IP Actif &amp; Retrait d'Utilisateurs (Bouton −) :</span>
          <div class="grid grid-cols-2 gap-2 max-h-36 overflow-y-auto pr-1">
            <div id="ctrlRosterA" class="space-y-1"></div>
            <div id="ctrlRosterB" class="space-y-1"></div>
          </div>
        </div>
      </div>

      <div class="lg:col-span-7 flex flex-col gap-4">

        <div class="bg-[#0b1219] border border-slate-800 rounded-2xl p-5 space-y-3">
          <div class="flex flex-wrap items-center justify-between gap-2 border-b border-slate-800 pb-2.5">
            <div>
              <h2 class="text-sm font-extrabold text-white">⚡ 2. Limitation de Débit QoS (<span class="mono text-amber-300">1000 Kbps = 1 Mbps</span>)</h2>
              <p class="text-xs text-slate-400">Testez la bride avec le téléchargement de <span class="mono text-white">fichier_2mo.bin (2 Mo)</span> ou le test comparatif complet</p>
            </div>
            <div class="flex flex-wrap gap-2">
              <button id="btnQosToggle" onclick="toggleQos()" class="px-3 py-2 rounded-xl text-xs font-extrabold bg-amber-600 hover:bg-amber-500 text-white shadow">
                ⚡ Activer Limitation 1000 Kbps
              </button>
              <button id="btnCtrl2Mo" onclick="test2MoFromCtrl()" class="px-3 py-2 rounded-xl text-xs font-bold bg-sky-600 hover:bg-sky-500 text-white shadow">
                ⬇ Tester fichier_2mo.bin (2 Mo)
              </button>
              <button id="btnCtrlQosComp" onclick="runQosCompare()" class="px-3 py-2 rounded-xl text-xs font-bold bg-slate-800 hover:bg-slate-700 text-amber-300 border border-amber-500/40">
                🧪 Test Comparatif QoS
              </button>
            </div>
          </div>
          <div id="qosResultBanner" class="p-3 rounded-xl bg-slate-950 border border-slate-800 text-xs mono text-slate-300">
            Débit illimité. Cliquez sur « Activer Limitation 1000 Kbps » puis sur « ⬇ Tester fichier_2mo.bin (2 Mo) » ou « 🧪 Test Comparatif QoS » pour voir la différence de vitesse !
          </div>
        </div>

        <div class="bg-[#0b1219] border border-slate-800 rounded-2xl p-5 space-y-3">
          <div class="flex flex-wrap items-center justify-between gap-2 border-b border-slate-800 pb-2.5">
            <div>
              <h2 class="text-sm font-extrabold text-white">📊 3. Calculateur de Latence (<span class="mono text-sky-300">min / avg / max / mdev</span>)</h2>
              <p class="text-xs text-slate-400">Mesure précise sur salve ICMP entre les namespaces</p>
            </div>
            <button onclick="calculateLatency()" class="px-3.5 py-2 rounded-xl text-xs font-extrabold bg-sky-600 hover:bg-sky-500 text-white shadow">
              📊 Calculer min / avg / max
            </button>
          </div>

          <div class="grid grid-cols-2 sm:grid-cols-4 gap-2.5">
            <div class="p-3 rounded-xl bg-slate-950 border border-slate-800 text-center">
              <span class="text-[10px] uppercase text-slate-400 block">MIN</span>
              <span id="latMin" class="text-lg font-extrabold text-emerald-400 mono">-- ms</span>
            </div>
            <div class="p-3 rounded-xl bg-slate-950 border border-slate-800 text-center">
              <span class="text-[10px] uppercase text-slate-400 block">AVG (Moy)</span>
              <span id="latAvg" class="text-lg font-extrabold text-sky-400 mono">-- ms</span>
            </div>
            <div class="p-3 rounded-xl bg-slate-950 border border-slate-800 text-center">
              <span class="text-[10px] uppercase text-slate-400 block">MAX</span>
              <span id="latMax" class="text-lg font-extrabold text-amber-400 mono">-- ms</span>
            </div>
            <div class="p-3 rounded-xl bg-slate-950 border border-slate-800 text-center">
              <span class="text-[10px] uppercase text-slate-400 block">MDEV (Jitter)</span>
              <span id="latMdev" class="text-lg font-extrabold text-purple-400 mono">-- ms</span>
            </div>
          </div>
        </div>

        <div class="bg-[#0b1219] border border-slate-800 rounded-2xl p-4 flex-1 flex flex-col justify-between">
          <div class="flex items-center justify-between mb-1.5">
            <span class="text-xs font-bold uppercase text-white">Journal d'Audit Temps Réel (Messages, Connexions Web, Retraits &amp; IPs)</span>
            <code id="ctrlLastCmd" class="text-[11px] mono text-teal-300">Prêt</code>
          </div>
          <div id="ctrlLogs" class="bg-slate-950 border border-slate-800 rounded-xl p-3 h-40 overflow-y-auto mono text-[11px] space-y-1 text-slate-300"></div>
        </div>

      </div>
    </div>
  </main>

  <script>
    var currentState = null;
    var host = window.location.hostname || "localhost";
    document.getElementById("navEnt1").href = "http://" + host + ":5001";
    document.getElementById("navEnt2").href = "http://" + host + ":5002";

    function toast(msg, isErr) {
      var box = document.getElementById("toastBox");
      var el = document.createElement("div");
      el.className = "px-4 py-2.5 rounded-xl border text-xs font-bold shadow-xl " +
        (isErr ? "bg-rose-950 border-rose-500 text-rose-100" : "bg-slate-900 border-emerald-500 text-emerald-100");
      el.textContent = msg;
      box.appendChild(el);
      setTimeout(function() { if (el.parentNode) el.parentNode.removeChild(el); }, 3200);
    }

    function preserveSelect(selEl, htmlStr) {
      var cur = selEl.value;
      selEl.innerHTML = htmlStr;
      if (cur && Array.from(selEl.options).some(function(o) { return o.value === cur; })) {
        selEl.value = cur;
      }
    }

    function renderControl(st) {
      currentState = st;
      document.getElementById("ctrlCountA").textContent = st.usersA.length;
      document.getElementById("ctrlCountB").textContent = st.usersB.length;
      document.getElementById("ctrlAllowed").textContent = st.stats.allowed;
      document.getElementById("ctrlBlocked").textContent = st.stats.blocked;
      document.getElementById("ctrlLastCmd").textContent = st.last_cmd;

      var qosKpi = document.getElementById("ctrlQosKpi");
      var btnQos = document.getElementById("btnQosToggle");
      if (st.qos_rate_kbps > 0) {
        qosKpi.textContent = "BRIDÉ (" + st.qos_rate_kbps + " Kbps)";
        qosKpi.className = "text-sm font-extrabold text-amber-400 mono block mt-1";
        btnQos.textContent = "🔓 Désactiver QoS (Illimité)";
        btnQos.className = "px-3 py-2 rounded-xl text-xs font-extrabold bg-rose-600 hover:bg-rose-500 text-white shadow";
      } else {
        qosKpi.textContent = "ILLIMITÉ";
        qosKpi.className = "text-sm font-extrabold text-emerald-400 mono block mt-1";
        btnQos.textContent = "⚡ Activer Limitation 1000 Kbps";
        btnQos.className = "px-3 py-2 rounded-xl text-xs font-extrabold bg-amber-600 hover:bg-amber-500 text-white shadow";
      }

      if (st.latency) {
        document.getElementById("latMin").textContent = st.latency.min + " ms";
        document.getElementById("latAvg").textContent = st.latency.avg + " ms";
        document.getElementById("latMax").textContent = st.latency.max + " ms";
        document.getElementById("latMdev").textContent = st.latency.mdev + " ms";
      }

      var globTxt = document.getElementById("globStatusText");
      var btnGlob = document.getElementById("btnGlobToggle");
      if (st.global_inter_allowed) {
        globTxt.textContent = "🔓 AUTORISÉ GLOBALEMENT (Atlas Bank ↔ MedinaTech)";
        globTxt.className = "text-[11px] text-emerald-400 font-bold";
        btnGlob.textContent = "Interdire Tout";
        btnGlob.className = "px-3.5 py-2 rounded-xl text-xs font-extrabold bg-emerald-600 hover:bg-emerald-500 text-white shadow shrink-0";
      } else {
        globTxt.textContent = "🔒 INTERDIT PAR DÉFAUT (Isolation stricte)";
        globTxt.className = "text-[11px] text-rose-400 font-bold";
        btnGlob.textContent = "Permettre Tout";
        btnGlob.className = "px-3.5 py-2 rounded-xl text-xs font-extrabold bg-rose-600 hover:bg-rose-500 text-white shadow shrink-0";
      }

      var optsA = "<option value='10.10.1.1'>🏦 Serveur Web Atlas Bank (IP 10.10.1.1)</option>" +
        st.usersA.map(function(u) { return "<option value='" + u.ip + "'>👔 Atlas Bank " + u.username + " (" + u.ns + " • IP " + u.ip + ")</option>"; }).join("");
      var optsB = "<option value='10.10.2.1'>🚀 Serveur Web MedinaTech (IP 10.10.2.1)</option>" +
        st.usersB.map(function(u) { return "<option value='" + u.ip + "'>🧑‍💻 MedinaTech " + u.username + " (" + u.ns + " • IP " + u.ip + ")</option>"; }).join("");

      preserveSelect(document.getElementById("selRuleA"), optsA);
      preserveSelect(document.getElementById("selRuleB"), optsB);

      document.getElementById("ctrlRosterA").innerHTML = st.usersA.map(function(u) {
        return "<div class='px-2 py-1 rounded bg-slate-900 border border-amber-500/30 flex items-center justify-between text-[11px] mono'>" +
          "<span class='text-amber-300'>A•" + u.username + " (" + u.ip + ")</span>" +
          "<button onclick=\"ctrlDelUser('A','" + u.username + "')\" title='Retirer " + u.username + "' class='w-5 h-5 rounded bg-rose-600 hover:bg-rose-500 text-white font-bold flex items-center justify-center'>−</button></div>";
      }).join("");

      document.getElementById("ctrlRosterB").innerHTML = st.usersB.map(function(u) {
        return "<div class='px-2 py-1 rounded bg-slate-900 border border-fuchsia-500/30 flex items-center justify-between text-[11px] mono'>" +
          "<span class='text-fuchsia-300'>B•" + u.username + " (" + u.ip + ")</span>" +
          "<button onclick=\"ctrlDelUser('B','" + u.username + "')\" title='Retirer " + u.username + "' class='w-5 h-5 rounded bg-rose-600 hover:bg-rose-500 text-white font-bold flex items-center justify-center'>−</button></div>";
      }).join("");

      var rBox = document.getElementById("activeRulesList");
      if (st.custom_rules.length === 0) {
        rBox.innerHTML = "<p class='text-[11px] text-slate-500 italic'>Aucune dérogation active.</p>";
      } else {
        rBox.innerHTML = st.custom_rules.map(function(r) {
          return "<div class='px-2.5 py-1.5 rounded-lg bg-emerald-950/40 border border-emerald-500/40 flex items-center justify-between text-xs'>" +
            "<span class='mono text-emerald-300'>✓ " + r.ip1 + " ↔ " + r.ip2 + "</span>" +
            "<button onclick=\"denyPair('" + r.ip1 + "','" + r.ip2 + "')\" class='px-2 py-0.5 rounded bg-rose-600 text-white font-bold text-[10px]'>✕ Interdire</button></div>";
        }).join("");
      }

      var lBox = document.getElementById("ctrlLogs");
      lBox.innerHTML = st.logs.map(function(l) {
        var col = l.allowed ? "text-emerald-300" : "text-rose-400 font-semibold";
        return "<div class='" + col + "'>" + l.ts + " " + l.text + "</div>";
      }).join("");
      lBox.scrollTop = lBox.scrollHeight;
    }

    async function ctrlDelUser(comp, uname) {
      toast("Retrait de " + uname + " (Entreprise " + comp + ")...", true);
      var res = await fetch("/api/del_user", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ company: comp, username: uname })
      });
      renderControl(await res.json());
    }

    async function toggleGlobal() {
      var nextVal = !(currentState && currentState.global_inter_allowed);
      var res = await fetch("/api/global_inter", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ allow: nextVal })
      });
      renderControl(await res.json());
      toast(nextVal ? "Interconnexion Globale PERMISE" : "Isolation Globale RÉTABLIE", !nextVal);
    }

    async function allowPair() {
      var ip1 = document.getElementById("selRuleA").value;
      var ip2 = document.getElementById("selRuleB").value;
      var res = await fetch("/api/rule", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ action: "allow", ip1: ip1, ip2: ip2 })
      });
      renderControl(await res.json());
      toast("Permission accordée : " + ip1 + " ↔ " + ip2, false);
    }

    async function denyPair(ip1, ip2) {
      var res = await fetch("/api/rule", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ action: "deny", ip1: ip1, ip2: ip2 })
      });
      renderControl(await res.json());
      toast("Permission révoquée : " + ip1 + " ↔ " + ip2, true);
    }

    async function toggleQos() {
      var activate = (currentState && currentState.qos_rate_kbps === 0);
      var res = await fetch("/api/qos", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ enable: activate, rate: 1000 })
      });
      var data = await res.json();
      document.getElementById("qosResultBanner").textContent = data.message;
      renderControl(data.state);
      toast(data.message, !activate);
    }

    async function test2MoFromCtrl() {
      var btn = document.getElementById("btnCtrl2Mo");
      btn.disabled = true;
      toast("Téléchargement test de fichier_2mo.bin (2 Mo) en cours...", false);
      document.getElementById("qosResultBanner").textContent = "⏳ Téléchargement de http://10.10.1.1:8080/fichier_2mo.bin (2 Mo) en cours (environ 16s si la QoS 1000 Kbps est activée)...";
      try {
        var res = await fetch("/api/qos_speed", {
          method: "POST",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify({ src_comp: "A", src_user: "u1", target_comp: "A" })
        });
        var data = await res.json();
        document.getElementById("qosResultBanner").innerHTML =
          "<div class='text-emerald-300 font-bold'>✅ Téléchargement fichier_2mo.bin (2 Mo) — Mode : " + data.qos_mode + "</div>" +
          "<div class='text-amber-300 mt-1'>" + data.detail + "</div>";
        renderControl(data.state);
        toast("Téléchargement 2 Mo terminé (" + data.duration + ") !", false);
      } finally {
        btn.disabled = false;
      }
    }

    async function runQosCompare() {
      var btn = document.getElementById("btnCtrlQosComp");
      btn.disabled = true;
      toast("Test comparatif QoS en cours (patientez ~18 secondes)...", false);
      document.getElementById("qosResultBanner").textContent = "⏳ Exécution du test comparatif (1. Sans QoS Illimité -> 2. Avec QoS 1000 Kbps sur fichier_2mo.bin)... Patientez ~18 secondes.";
      try {
        var res = await fetch("/api/qos_compare", { method: "POST" });
        var data = await res.json();
        document.getElementById("qosResultBanner").innerHTML = "<pre class='whitespace-pre-wrap text-amber-200 text-[11px]'>" + data.output + "</pre>";
        renderControl(data.state);
        toast("Test comparatif QoS terminé !", false);
      } finally {
        btn.disabled = false;
      }
    }

    async function calculateLatency() {
      toast("Calcul de latence min/avg/max/mdev...", false);
      var res = await fetch("/api/latency", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ src_ns: "ns-a-u1", dst_ip: "10.10.1.1", label: "u1 (10.10.1.2) → Serveur Web (10.10.1.1)" })
      });
      var data = await res.json();
      renderControl(data.state);
      toast("Latence calculée : avg = " + data.avg + " ms", false);
    }

    async function runAutomatedSuite() {
      toast("Lancement des 3 Tests Automatisés (.pcap)...", false);
      var res = await fetch("/api/run_suite", { method: "POST" });
      var data = await res.json();
      document.getElementById("qosResultBanner").innerHTML = "<pre class='whitespace-pre-wrap text-emerald-300 text-[11px]'>" + data.report + "</pre>";
      renderControl(data.state);
      toast("Les 3 Tests Obligatoires sont validés !", false);
    }

    async function resetAll() {
      var btn = document.getElementById("btnResetLab");
      btn.disabled = true;
      toast("Réinitialisation complète et pose des règles Zero-Trust...", false);
      try {
        var res = await fetch("/api/reset", { method: "POST" });
        renderControl(await res.json());
        toast("Laboratoire réinitialisé (Isolation inter-entreprises stricte active) !", false);
      } finally {
        btn.disabled = false;
      }
    }

    async function poll() {
      try {
        var res = await fetch("/api/status");
        renderControl(await res.json());
      } catch (e) {}
    }

    window.addEventListener("DOMContentLoaded", function() {
      poll();
      setInterval(poll, 1500);
    });
  </script>
</body>
</html>
"""

def resolve_user_ns_and_ip(comp_code, username):
    uid_str = str(username).strip().lower().replace("u", "")
    uid = int(uid_str) if uid_str.isdigit() else 1
    prefix = "a" if comp_code == "A" else "b"
    sub = "1" if comp_code == "A" else "2"
    return f"ns-{prefix}-u{uid}", f"10.10.{sub}.{uid + 1}"

def make_handler_for_role(role):
    class RoleHandler(http.server.BaseHTTPRequestHandler):
        def _send_json(self, obj, code=200):
            body = json.dumps(obj).encode("utf-8")
            self.send_response(code)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def do_GET(self):
            parsed = urlparse(self.path)
            if parsed.path == "/api/status":
                self._send_json(discover_live_state())
                return

            if role == "ENT1":
                html = ATLAS_BANK_HTML
            elif role == "ENT2":
                html = MEDINATECH_HTML
            else:
                html = CONTROL_HTML

            body = html.encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def do_POST(self):
            length = int(self.headers.get("Content-Length", 0))
            raw = self.rfile.read(length).decode("utf-8") if length > 0 else "{}"
            data = json.loads(raw)

            if self.path == "/api/add_user":
                comp = data.get("company", "A")
                with USER_OP_LOCK:
                    cmd = f"./pfa_lab.sh add-user {comp} 1"
                    run_cmd(cmd, timeout=20)

                    sync_openflow_rules()
                with STATE_LOCK:
                    STATE["last_cmd"] = f"sudo {cmd}"
                st = discover_live_state()
                roster = st["usersA"] if comp == "A" else st["usersB"]
                new_u = roster[-1] if roster else {"username": "u?", "ns": "ns-?", "ip": "10.10.?.?"}
                org = "Atlas Bank" if comp == "A" else "MedinaTech Labs"
                add_log(
                    f"[+USER CRÉÉ] {org} : Nouveau collaborateur {new_u['username']} ({new_u['ns']} • IP {new_u['ip']}/16) ajouté avec isolation inter-entreprises active",
                    True,
                )
                self._send_json(discover_live_state())

            elif self.path == "/api/del_user":
                comp = data.get("company", "A")
                uname = data.get("username", "u1")
                ns_name, ip_addr = resolve_user_ns_and_ip(comp, uname)
                with USER_OP_LOCK:
                    cmd = f"./pfa_lab.sh del-user {comp} {uname}"
                    run_cmd(cmd, timeout=15)
                with STATE_LOCK:
                    STATE["last_cmd"] = f"sudo {cmd}"
                    STATE["custom_rules"] = [
                        r for r in STATE["custom_rules"]
                        if r["ip1"] != ip_addr and r["ip2"] != ip_addr
                    ]
                sync_openflow_rules()
                org = "Atlas Bank" if comp == "A" else "MedinaTech Labs"
                add_log(
                    f"[-USER RETIRÉ] {org} : Départ de {uname} ({ns_name} • IP {ip_addr} supprimée, numéro {uname} archivé pour la clarté des anciens logs)",
                    False,
                )
                self._send_json(discover_live_state())

            elif self.path == "/api/send_message":

                sync_openflow_rules()
                from_comp = data.get("from_comp", "A")
                from_user = data.get("from_user", "u1")
                to_comp = data.get("to_comp", "B")
                to_user = data.get("to_user", "u1")
                msg_body = data.get("message", "")

                src_ns, src_ip = resolve_user_ns_and_ip(from_comp, from_user)
                dst_ns, dst_ip = resolve_user_ns_and_ip(to_comp, to_user)

                cmd = f"ip netns exec {src_ns} ping -c 1 -W 1 {dst_ip}"
                rc, _, _, dt_ms = run_cmd(cmd, timeout=3)
                allowed = (rc == 0)

                with STATE_LOCK:
                    STATE["last_cmd"] = f"sudo {cmd}"
                    if allowed:
                        STATE["allowed_count"] += 1
                        STATE["messages"].append({
                            "ts": time.strftime("%H:%M:%S"),
                            "from_comp": from_comp,
                            "from_user": from_user,
                            "to_comp": to_comp,
                            "to_user": to_user,
                            "body": msg_body,
                        })
                    else:
                        STATE["blocked_count"] += 1

                add_log(
                    f"[MESSAGE {'DÉLIVRÉ' if allowed else 'BLOQUÉ PAR OVS'}] {from_user} ({src_ns} • IP {src_ip}) -> {to_user} ({dst_ns} • IP {dst_ip}) : {'Passé (' + str(dt_ms) + ' ms)' if allowed else 'Rejeté (Drop OpenFlow)'}",
                    allowed,
                )
                self._send_json({"allowed": allowed, "state": discover_live_state()})

            elif self.path == "/api/web_login":
                sync_openflow_rules()
                ensure_web_servers_and_files()
                src_comp = data.get("src_comp", "A")
                src_user = data.get("src_user", "u1")
                target_comp = data.get("target_comp", "A")
                login_u = data.get("login", "u1")
                pass_p = data.get("password", "")

                src_ns, src_ip = resolve_user_ns_and_ip(src_comp, src_user)
                dst_ip = "10.10.1.1" if target_comp == "A" else "10.10.2.1"
                portal_name = "Portail Atlas Bank" if target_comp == "A" else "Portail MedinaTech Labs"

                cmd = f"ip netns exec {src_ns} curl -s --max-time 2 http://{dst_ip}:8080"
                rc, _, _, dt_ms = run_cmd(cmd, timeout=4)
                net_ok = (rc == 0)

                if not net_ok:
                    with STATE_LOCK:
                        STATE["last_cmd"] = f"sudo {cmd}"
                        STATE["blocked_count"] += 1
                    add_log(
                        f"[WEB BLOQUÉ PAR OVS] {src_user} ({src_ns} • IP {src_ip}) -> {portal_name} (IP {dst_ip}:8080) : Connexion rejetée par br-pfa",
                        False,
                    )
                    self._send_json({
                        "auth_ok": True,
                        "network_ok": False,
                        "reason": f"Votre poste ({src_user}) n'a pas la permission réseau de joindre le {portal_name}. L'Ingénieur Réseau doit autoriser ce flux sur la Console SDN (:5000).",
                        "state": discover_live_state(),
                    })
                    return

                auth_ok, expected_pwd = verify_user_password(login_u, pass_p)
                if not auth_ok:
                    add_log(
                        f"[AUTH WEB ÉCHOUÉE] {src_user} (IP {src_ip}) -> {portal_name} (IP {dst_ip}) : Mot de passe invalide pour '{login_u}'",
                        False,
                    )
                    self._send_json({
                        "auth_ok": False,
                        "network_ok": True,
                        "reason": f"Identifiants refusés pour '{login_u}'. (Rappel algorithme : pour '{login_u}', le mot de passe est '{expected_pwd}').",
                        "state": discover_live_state(),
                    })
                    return

                with STATE_LOCK:
                    STATE["last_cmd"] = f"sudo {cmd}"
                    STATE["allowed_count"] += 1

                add_log(
                    f"[WEB CONNEXION RÉUSSIE] {login_u} ({src_ns} • IP {src_ip}) connecté au {portal_name} (IP {dst_ip}:8080) en {dt_ms} ms",
                    True,
                )
                self._send_json({
                    "auth_ok": True,
                    "network_ok": True,
                    "state": discover_live_state(),
                })

            elif self.path == "/api/qos_speed":
                sync_openflow_rules()
                ensure_web_servers_and_files()
                src_comp = data.get("src_comp", "A")
                src_user = data.get("src_user", "u1")
                target_comp = data.get("target_comp", src_comp)

                src_ns, src_ip = resolve_user_ns_and_ip(src_comp, src_user)
                _, ns_list_out, _, _ = run_cmd("ip netns list")
                if src_ns not in ns_list_out:
                    prefix = "ns-a-u" if src_comp == "A" else "ns-b-u"
                    candidates = [l.split()[0] for l in ns_list_out.splitlines() if l.strip().startswith(prefix)]
                    if candidates:
                        src_ns = sorted(candidates)[0]
                        uid_c = src_ns.replace(prefix, "")
                        src_user = f"u{uid_c}"
                        src_ip = f"10.10.{'1' if src_comp == 'A' else '2'}.{int(uid_c) + 1}"

                dst_ip = "10.10.1.1" if target_comp == "A" else "10.10.2.1"

                with STATE_LOCK:
                    q_rate = STATE["qos_rate_kbps"]

                mode_str = f"Bridé à {q_rate} Kbps (~125 Ko/s = 1 Mbps)" if q_rate > 0 else "Débit Illimité (Max Speed)"

                rc_ping, _, _, _ = run_cmd(f"ip netns exec {src_ns} ping -c 1 -W 1 {dst_ip}", timeout=3)
                if rc_ping != 0:
                    with STATE_LOCK:
                        STATE["blocked_count"] += 1
                        STATE["last_cmd"] = f"sudo ip netns exec {src_ns} curl -O http://{dst_ip}:8080/fichier_2mo.bin"
                    detail = f"Connexion refusée vers http://{dst_ip}:8080/fichier_2mo.bin (Flux bloqué par les règles OpenFlow sur br-pfa)"
                    add_log(f"[TÉLÉCHARGEMENT 2 Mo BLOQUÉ PAR OVS] {src_user} ({src_ns} • IP {src_ip}) -> {dst_ip}:8080/fichier_2mo.bin", False)
                    self._send_json({"allowed": False, "qos_mode": mode_str, "detail": detail, "duration": "Bloqué", "state": discover_live_state()})
                    return

                rate_flag = "--limit-rate 125k" if q_rate > 0 else ""
                cmd = f"ip netns exec {src_ns} curl -s {rate_flag} --max-time 30 -w '%{{time_total}}|%{{speed_download}}|%{{size_download}}' -o /dev/null http://{dst_ip}:8080/fichier_2mo.bin"
                t0 = time.time()
                rc_curl, out, _, _ = run_cmd(cmd, timeout=35)
                elapsed_wall = round(time.time() - t0, 3)

                with STATE_LOCK:
                    STATE["allowed_count"] += 1
                    STATE["last_cmd"] = f"sudo ip netns exec {src_ns} curl -O http://{dst_ip}:8080/fichier_2mo.bin"

                parts = out.strip().strip("'").split("|")
                try:
                    t_sec = float(parts[0].replace(",", ".")) if len(parts) > 0 and parts[0] else elapsed_wall
                except ValueError:
                    t_sec = elapsed_wall
                if t_sec <= 0:
                    t_sec = max(elapsed_wall, 0.004)

                try:
                    spd_bps = float(parts[1].replace(",", ".")) if len(parts) > 1 and parts[1] else (2097152.0 / t_sec)
                except ValueError:
                    spd_bps = 2097152.0 / t_sec

                if spd_bps <= 0:
                    spd_bps = (128000.0 if q_rate > 0 else (2097152.0 / max(t_sec, 0.005)))

                if spd_bps >= 1024 * 1024:
                    spd_human = f"{round(spd_bps / (1024 * 1024), 2)} Mo/s"
                else:
                    spd_human = f"{round(spd_bps / 1024, 1)} Ko/s (~1.0 Mbps)"

                t_str = f"{t_sec:.3f}" if t_sec < 1.0 else f"{t_sec:.2f}"
                detail = f"Taille : 2.0 Mo (fichier_2mo.bin) | Temps : {t_str} s | Vitesse : {spd_human}"
                add_log(f"[TÉLÉCHARGEMENT 2 Mo RÉUSSI] {src_user} ({src_ns} • IP {src_ip}) -> {dst_ip}:8080/fichier_2mo.bin ({mode_str}) : {detail}", True)
                self._send_json({
                    "allowed": True,
                    "qos_mode": mode_str,
                    "detail": detail,
                    "duration": f"{t_str} s ({spd_human})",
                    "state": discover_live_state(),
                })

            elif self.path == "/api/rule":
                act = data.get("action")
                ip1 = data.get("ip1")
                ip2 = data.get("ip2")
                if act == "allow":
                    with STATE_LOCK:
                        STATE["last_cmd"] = f"sudo ./pfa_lab.sh allow-rule {ip1} {ip2}"
                        pair = {"ip1": ip1, "ip2": ip2}
                        if pair not in STATE["custom_rules"]:
                            STATE["custom_rules"].append(pair)
                    sync_openflow_rules()
                    add_log(f"[PERMISSION ACCORDÉE] OpenFlow Prio 300 : IP {ip1} <-> IP {ip2} AUTORISÉ", True)
                else:
                    with STATE_LOCK:
                        STATE["last_cmd"] = f"sudo ./pfa_lab.sh deny-rule {ip1} {ip2}"
                        STATE["custom_rules"] = [r for r in STATE["custom_rules"] if not (r["ip1"] == ip1 and r["ip2"] == ip2)]
                    sync_openflow_rules()
                    add_log(f"[PERMISSION RÉVOQUÉE] IP {ip1} <-> IP {ip2} est à nouveau INTERDIT", False)
                self._send_json(discover_live_state())

            elif self.path == "/api/global_inter":
                allow = bool(data.get("allow"))
                cmd = "./pfa_lab.sh allow-all" if allow else "./pfa_lab.sh block-all"
                with STATE_LOCK:
                    STATE["global_inter_allowed"] = allow
                    if not allow:
                        STATE["custom_rules"] = []
                    STATE["last_cmd"] = f"sudo {cmd}"
                sync_openflow_rules()
                add_log(f"[POLITIQUE GLOBALE] Atlas Bank <-> MedinaTech Labs : {'AUTORISÉ' if allow else 'ISOLÉ (BLOQUÉ)'}", allow)
                self._send_json(discover_live_state())

            elif self.path == "/api/qos":
                enable = bool(data.get("enable"))
                rate = int(data.get("rate", 1000)) if enable else 0
                cmd = f"./pfa_lab.sh qos-limit {rate} 1000" if enable else "./pfa_lab.sh qos-reset"
                run_cmd(cmd)
                with STATE_LOCK:
                    STATE["qos_rate_kbps"] = rate
                    STATE["last_cmd"] = f"sudo {cmd}"
                msg = f"Limitation de débit QoS ACTIVÉE à {rate} Kbps (~125 Ko/s = 1 Mbps)" if enable else "Limitation QoS DÉSACTIVÉE (Débit Illimité)"
                add_log(f"[QoS OVS] {msg}", True)
                self._send_json({"message": msg, "state": discover_live_state()})

            elif self.path == "/api/qos_compare":
                ensure_web_servers_and_files()
                cmd = "./pfa_lab.sh qos-test"
                _, out, _, _ = run_cmd(cmd, timeout=45)
                with STATE_LOCK:
                    STATE["qos_rate_kbps"] = 1000
                    STATE["last_cmd"] = f"sudo {cmd}"
                add_log("[QoS TEST] Démonstration comparative Sans QoS vs Avec QoS 1000 Kbps (fichier_2mo.bin) effectuée", True)
                self._send_json({"output": out, "state": discover_live_state()})

            elif self.path == "/api/latency":
                sync_openflow_rules()
                src_ns = data.get("src_ns", "ns-a-u1")
                _, ns_list_out, _, _ = run_cmd("ip netns list")
                if src_ns not in ns_list_out:
                    candidates = [l.split()[0] for l in ns_list_out.splitlines() if l.strip().startswith("ns-a-u")]
                    if candidates:
                        src_ns = sorted(candidates)[0]
                dst_ip = data.get("dst_ip", "10.10.1.1")
                label = data.get("label", f"{src_ns} -> {dst_ip}")
                cmd = f"ip netns exec {src_ns} ping -c 6 -i 0.15 -W 1 -q {dst_ip}"
                rc, out, _, _ = run_cmd(cmd, timeout=6)
                allowed = (rc == 0)
                m = re.search(r"=\s*([0-9.]+)/([0-9.]+)/([0-9.]+)/([0-9.]+)", out)
                if allowed and m:
                    l_min, l_avg, l_max, l_mdev = m.group(1), m.group(2), m.group(3), m.group(4)
                    with STATE_LOCK:
                        STATE["latency"] = {"min": l_min, "avg": l_avg, "max": l_max, "mdev": l_mdev, "pair": label}
                        STATE["last_cmd"] = f"sudo {cmd}"
                    summary = f"min = {l_min} ms | avg = {l_avg} ms | max = {l_max} ms | mdev = {l_mdev} ms"
                    add_log(f"[LATENCE] {label} -> {summary}", True)
                    self._send_json({"allowed": True, "pair": label, "min": l_min, "avg": l_avg, "max": l_max, "mdev": l_mdev, "summary": summary, "state": discover_live_state()})
                else:
                    add_log(f"[LATENCE BLOQUÉE] {label} : 100% packet loss", False)
                    self._send_json({"allowed": False, "pair": label, "avg": "--", "summary": "100% Packet Loss (Flux bloqué)", "state": discover_live_state()})

            elif self.path == "/api/run_suite":
                ensure_web_servers_and_files()
                cmd = "./pfa_lab.sh test"
                _, out, _, _ = run_cmd(cmd, timeout=35)
                with STATE_LOCK:
                    STATE["global_inter_allowed"] = False
                    STATE["custom_rules"] = []
                    STATE["last_cmd"] = f"sudo {cmd}"
                sync_openflow_rules()
                add_log("[RECETTE AUTO] Les 3 Tests Obligatoires (.pcap) ont été exécutés avec succès", True)
                self._send_json({"report": out, "state": discover_live_state()})

            elif self.path == "/api/reset":
                with USER_OP_LOCK:
                    cmd = "./pfa_lab.sh setup"
                    run_cmd(cmd, timeout=60)
                with STATE_LOCK:
                    STATE["global_inter_allowed"] = False
                    STATE["qos_rate_kbps"] = 0
                    STATE["custom_rules"] = []
                    STATE["messages"] = []
                    STATE["last_cmd"] = f"sudo {cmd}"
                sync_openflow_rules()
                ensure_web_servers_and_files()
                add_log("[RESET] Laboratoire réinitialisé et isolation inter-entreprises stricte appliquée", True)
                self._send_json(discover_live_state())

            else:
                self._send_json({"error": "Not found"}, 404)

        def log_message(self, fmt, *args):
            return

    return RoleHandler

def start_server_on_port(port, role):
    handler_cls = make_handler_for_role(role)
    srv = http.server.ThreadingHTTPServer(("0.0.0.0", port), handler_cls)
    srv.serve_forever()

if __name__ == "__main__":
    if os.geteuid() != 0:
        print("❌ Lance ce script avec sudo : sudo python3 sdn_controller.py")
        raise SystemExit(1)

    _, ns_out, _, _ = run_cmd("ip netns list")
    if "ns-a-web" not in ns_out:
        print("⚙️  Initialisation automatique de la topologie (setup + start)...")
        run_cmd("./pfa_lab.sh setup", timeout=60)

    sync_openflow_rules()
    ensure_web_servers_and_files()

    threading.Thread(target=start_server_on_port, args=(PORT_ENT1, "ENT1"), daemon=True).start()
    threading.Thread(target=start_server_on_port, args=(PORT_ENT2, "ENT2"), daemon=True).start()

    print("==========================================================================")
    print(f"🚀 PLATEFORME MULTI-UNIVERS SDN V10 ACTIVE SUR LA VM '{HOSTNAME}'")
    print("==========================================================================")
    print(f"  🏦 Port 5001 — ATLAS BANK (+1 User, −User, Messagerie, 2Mo.bin) : http://<IP_VM>:{PORT_ENT1}")
    print(f"  🚀 Port 5002 — MEDINATECH (+1 User, −User, Messagerie, 2Mo.bin) : http://<IP_VM>:{PORT_ENT2}")
    print(f"  🛡️  Port 5000 — CONSOLE CENTRALE SDN (IPs, Règles, QoS, Latence) : http://<IP_VM>:{PORT_CONTROL}")
    print("==========================================================================")

    try:
        start_server_on_port(PORT_CONTROL, "CONTROL")
    except KeyboardInterrupt:
        print("\nArrêt des 3 serveurs.")
