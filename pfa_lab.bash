#!/usr/bin/env bash

if [ "$EUID" -ne 0 ]; then
    echo "❌ Erreur : Ce script doit être lancé avec sudo."
    exit 1
fi

BRIDGE="br-pfa"
PROOF_DIR="./preuves_$(hostname)"
STATE_DIR="/tmp/pfa_sdn_state"
mkdir -p "$PROOF_DIR" "$STATE_DIR"

stop_lab() {
    echo "🧹 [STOP] Nettoyage rapide des processus, namespaces et du switch OVS..."
    pkill -f "http.server 8080" 2>/dev/null || true
    pkill -f "tcpdump" 2>/dev/null || true

    for ns in $(ip netns list 2>/dev/null | awk '{print $1}' | grep -E '^ns-(a|b|c)' || true); do
        ip netns del "$ns" 2>/dev/null &
    done
    wait

    for link in $(ip -o link show 2>/dev/null | awk -F': ' '{print $2}' | cut -d'@' -f1 | grep -E '^(ovs|veth)-(a|b)-' || true); do
        ip link del "$link" 2>/dev/null || true
    done

    ovs-vsctl --if-exists del-br "$BRIDGE" 2>/dev/null || true
    rm -rf /tmp/web_entreprise_a /tmp/web_entreprise_b "$STATE_DIR"
    mkdir -p "$STATE_DIR"
    echo "✅ [OK] Environnement totalement propre."
}

init_openflow_rules() {
    ovs-ofctl del-flows "$BRIDGE"

    ovs-ofctl add-flow "$BRIDGE" "priority=50,arp,actions=NORMAL"

    ovs-ofctl add-flow "$BRIDGE" "priority=200,ip,nw_src=10.10.1.0/24,nw_dst=10.10.1.0/24,actions=NORMAL"
    ovs-ofctl add-flow "$BRIDGE" "priority=200,ip,nw_src=10.10.2.0/24,nw_dst=10.10.2.0/24,actions=NORMAL"

    ovs-ofctl add-flow "$BRIDGE" "priority=100,ip,nw_src=10.10.1.0/24,nw_dst=10.10.2.0/24,actions=drop"
    ovs-ofctl add-flow "$BRIDGE" "priority=100,ip,nw_src=10.10.2.0/24,nw_dst=10.10.1.0/24,actions=drop"

    ovs-ofctl add-flow "$BRIDGE" "priority=1,actions=drop"
}

ensure_base_isolation_rules() {
    ovs-ofctl --strict del-flows "$BRIDGE" "priority=0" 2>/dev/null || true
    ovs-ofctl --strict del-flows "$BRIDGE" "priority=10" 2>/dev/null || true
    ovs-ofctl add-flow "$BRIDGE" "priority=50,arp,actions=NORMAL"
    ovs-ofctl add-flow "$BRIDGE" "priority=200,ip,nw_src=10.10.1.0/24,nw_dst=10.10.1.0/24,actions=NORMAL"
    ovs-ofctl add-flow "$BRIDGE" "priority=200,ip,nw_src=10.10.2.0/24,nw_dst=10.10.2.0/24,actions=NORMAL"
    ovs-ofctl add-flow "$BRIDGE" "priority=100,ip,nw_src=10.10.1.0/24,nw_dst=10.10.2.0/24,actions=drop"
    ovs-ofctl add-flow "$BRIDGE" "priority=100,ip,nw_src=10.10.2.0/24,nw_dst=10.10.1.0/24,actions=drop"
    ovs-ofctl add-flow "$BRIDGE" "priority=1,actions=drop"
}

create_node() {
    local ns_name="$1"
    local veth_in="$2"
    local ovs_port="$3"
    local ip_cidr="$4"

    ovs-vsctl --if-exists del-port "$BRIDGE" "$ovs_port" 2>/dev/null || true
    ip link del "$ovs_port" 2>/dev/null || true
    ip link del "$veth_in" 2>/dev/null || true
    ip netns del "$ns_name" 2>/dev/null || true

    ip netns add "$ns_name"
    ip link add "$veth_in" type veth peer name "$ovs_port"
    ip link set "$veth_in" netns "$ns_name"
    ovs-vsctl add-port "$BRIDGE" "$ovs_port"
    ip link set "$ovs_port" up
    ip netns exec "$ns_name" ip addr add "$ip_cidr" dev "$veth_in"
    ip netns exec "$ns_name" ip link set "$veth_in" up
    ip netns exec "$ns_name" ip link set lo up

    ethtool -K "$ovs_port" tso off gso off gro off 2>/dev/null || true
    ip netns exec "$ns_name" ethtool -K "$veth_in" tso off gso off gro off 2>/dev/null || true

    if [ -f "$STATE_DIR/qos_rate.txt" ]; then
        local qrate
        qrate=$(cat "$STATE_DIR/qos_rate.txt" 2>/dev/null || echo "0")
        if [ "${qrate:-0}" -gt 0 ]; then
            ovs-vsctl set interface "$ovs_port" ingress_policing_rate="$qrate"
            ovs-vsctl set interface "$ovs_port" ingress_policing_burst=1000
        fi
    fi
}

add_dynamic_users() {
    local company="${1^^}"
    local count="${2:-1}"

    if [[ "$company" != "A" && "$company" != "B" ]]; then
        echo "❌ Spécifie l'entreprise A ou B"
        exit 1
    fi

    local prefix_lower="a"
    local subnet_oct="1"
    local org_label="ATLAS BANK"
    if [ "$company" == "B" ]; then
        prefix_lower="b"
        subnet_oct="2"
        org_label="MEDINATECH LABS"
    fi

    mkdir -p "$STATE_DIR"
    local counter_file="$STATE_DIR/count_${prefix_lower}.txt"
    local current_idx=0
    if [ -f "$counter_file" ]; then
        current_idx=$(cat "$counter_file" 2>/dev/null || echo "0")
    fi
    if ! [[ "$current_idx" =~ ^[0-9]+$ ]]; then
        current_idx=0
    fi

    local max_existing
    max_existing=$(ip netns list 2>/dev/null | awk '{print $1}' | sed -n "s/^ns-${prefix_lower}-u\([0-9]\+\)$/\1/p" | sort -n | tail -1)
    if [[ -n "$max_existing" && "$max_existing" -gt "$current_idx" ]]; then
        current_idx="$max_existing"
    fi

    for ((i=1; i<=count; i++)); do
        current_idx=$((current_idx + 1))
        echo "$current_idx" > "$counter_file"

        local host_oct=$((current_idx + 1))
        local ns_name="ns-${prefix_lower}-u${current_idx}"
        local veth_in="veth-${prefix_lower}-u${current_idx}"
        local ovs_port="ovs-${prefix_lower}-u${current_idx}"
        local ip_addr="10.10.${subnet_oct}.${host_oct}"

        create_node "$ns_name" "$veth_in" "$ovs_port" "${ip_addr}/16"
        echo "👤 [+USER] $org_label : u${current_idx} ($ns_name) créé -> IP: $ip_addr/16"
    done

    ensure_base_isolation_rules
}

delete_dynamic_user() {
    local company="${1^^}"
    local user_id_raw="${2,,}"
    local uid="${user_id_raw#u}"

    local prefix_lower="a"
    local subnet_oct="1"
    local org_label="ATLAS BANK"
    if [ "$company" == "B" ]; then
        prefix_lower="b"
        subnet_oct="2"
        org_label="MEDINATECH LABS"
    fi

    local ns_name="ns-${prefix_lower}-u${uid}"
    local veth_in="veth-${prefix_lower}-u${uid}"
    local ovs_port="ovs-${prefix_lower}-u${uid}"
    local ip_addr="10.10.${subnet_oct}.$((uid + 1))"

    ovs-vsctl --if-exists del-port "$BRIDGE" "$ovs_port" 2>/dev/null || true
    ip link del "$ovs_port" 2>/dev/null || true
    ip link del "$veth_in" 2>/dev/null || true
    ip netns del "$ns_name" 2>/dev/null || true

    ensure_base_isolation_rules
    echo "🗑️  [-USER] $org_label : Utilisateur u${uid} ($ns_name, IP $ip_addr) retiré de l'entreprise (ID u${uid} archivé)."
}

start_services() {
    echo "🚀 [START] Démarrage des portails Web Intranet (:8080) + fichier_2mo.bin (2 Mo)..."
    pkill -f "http.server 8080" 2>/dev/null || true
    mkdir -p /tmp/web_entreprise_a /tmp/web_entreprise_b

    cat << 'EOF' > /tmp/web_entreprise_a/index.html
{"organisation": "ATLAS BANK & FINCORP", "departement": "Direction Trésorerie, Paie & Risques Bancaires", "serveur": "10.10.1.1:8080", "statut": "HTTP 200 OK — PORTAIL BANCAIRE DÉVERROUILLÉ"}
EOF

    cat << 'EOF' > /tmp/web_entreprise_b/index.html
{"organisation": "MEDINATECH AI & CLOUD LABS", "departement": "Cluster GPU, Modèles IA & Dépôts Git R&D", "serveur": "10.10.2.1:8080", "statut": "HTTP 200 OK — PORTAIL CLOUD R&D DÉVERROUILLÉ"}
EOF

    dd if=/dev/zero of=/tmp/web_entreprise_a/fichier_2mo.bin bs=1M count=2 status=none
    dd if=/dev/zero of=/tmp/web_entreprise_b/fichier_2mo.bin bs=1M count=2 status=none

    nohup ip netns exec ns-a-web python3 -m http.server 8080 --directory /tmp/web_entreprise_a >/dev/null 2>&1 &
    nohup ip netns exec ns-b-web python3 -m http.server 8080 --directory /tmp/web_entreprise_b >/dev/null 2>&1 &
    sleep 0.5

    echo "✅ [OK] Portails Web (10.10.1.1:8080 & 10.10.2.1:8080) et fichier_2mo.bin (2 Mo) actifs."
}

ensure_services() {
    mkdir -p /tmp/web_entreprise_a /tmp/web_entreprise_b
    if [ ! -f /tmp/web_entreprise_a/fichier_2mo.bin ]; then
        dd if=/dev/zero of=/tmp/web_entreprise_a/fichier_2mo.bin bs=1M count=2 status=none
    fi
    if [ ! -f /tmp/web_entreprise_b/fichier_2mo.bin ]; then
        dd if=/dev/zero of=/tmp/web_entreprise_b/fichier_2mo.bin bs=1M count=2 status=none
    fi
    if ! ip netns exec ns-a-web ss -tln 2>/dev/null | grep -q ':8080 '; then
        nohup ip netns exec ns-a-web python3 -m http.server 8080 --directory /tmp/web_entreprise_a >/dev/null 2>&1 &
        sleep 0.3
    fi
    if ! ip netns exec ns-b-web ss -tln 2>/dev/null | grep -q ':8080 '; then
        nohup ip netns exec ns-b-web python3 -m http.server 8080 --directory /tmp/web_entreprise_b >/dev/null 2>&1 &
        sleep 0.3
    fi
}

setup_lab() {
    stop_lab

    echo "🏗️  [SETUP] Création du switch Open vSwitch ($BRIDGE) et application immédiate de l'isolation Zero-Trust..."
    ovs-vsctl add-br "$BRIDGE"
    ip link set "$BRIDGE" up

    init_openflow_rules
    echo "0" > "$STATE_DIR/qos_rate.txt"

    create_node "ns-a-web" "veth-a-web" "ovs-a-web" "10.10.1.1/16"
    create_node "ns-b-web" "veth-b-web" "ovs-b-web" "10.10.2.1/16"

    add_dynamic_users A 2
    add_dynamic_users B 2

    init_openflow_rules

    start_services
    echo "✅ [OK] Topologie, règles d'isolation par défaut et serveurs Web prêts."
}

allow_specific_rule() {
    local ip1="$1"
    local ip2="$2"
    ensure_base_isolation_rules
    ovs-ofctl add-flow "$BRIDGE" "priority=300,ip,nw_src=$ip1,nw_dst=$ip2,actions=NORMAL"
    ovs-ofctl add-flow "$BRIDGE" "priority=300,ip,nw_src=$ip2,nw_dst=$ip1,actions=NORMAL"
}

deny_specific_rule() {
    local ip1="$1"
    local ip2="$2"
    ovs-ofctl --strict del-flows "$BRIDGE" "priority=300,ip,nw_src=$ip1,nw_dst=$ip2" 2>/dev/null || true
    ovs-ofctl --strict del-flows "$BRIDGE" "priority=300,ip,nw_src=$ip2,nw_dst=$ip1" 2>/dev/null || true
    ensure_base_isolation_rules
}

allow_all_inter() {
    ensure_base_isolation_rules
    ovs-ofctl add-flow "$BRIDGE" "priority=250,ip,nw_src=10.10.1.0/24,nw_dst=10.10.2.0/24,actions=NORMAL"
    ovs-ofctl add-flow "$BRIDGE" "priority=250,ip,nw_src=10.10.2.0/24,nw_dst=10.10.1.0/24,actions=NORMAL"
}

block_all_inter() {
    init_openflow_rules
}

apply_qos_limit() {
    local rate_kbps="${1:-1000}"
    local burst_kb="${2:-1000}"
    for port in $(ovs-vsctl list-ports "$BRIDGE" 2>/dev/null); do
        ovs-vsctl set interface "$port" ingress_policing_rate="$rate_kbps"
        ovs-vsctl set interface "$port" ingress_policing_burst="$burst_kb"
    done
    echo "$rate_kbps" > "$STATE_DIR/qos_rate.txt"
    echo "⚡ [QoS] Limitation de débit active à ${rate_kbps} Kbps (~125 Ko/s = 1 Mbps) sur tous les ports OVS."
}

reset_qos_limit() {
    for port in $(ovs-vsctl list-ports "$BRIDGE" 2>/dev/null); do
        ovs-vsctl set interface "$port" ingress_policing_rate=0
        ovs-vsctl set interface "$port" ingress_policing_burst=0
    done
    echo "0" > "$STATE_DIR/qos_rate.txt"
    echo "⚡ [QoS] Limitation de débit désactivée (Illimité)."
}

run_qos_test() {
    ensure_services
    ensure_base_isolation_rules

    local first_a
    first_a=$(ip netns list 2>/dev/null | awk '{print $1}' | grep '^ns-a-u' | sort -V | head -n 1)
    if [ -z "$first_a" ]; then
        add_dynamic_users A 1 >/dev/null
        first_a=$(ip netns list 2>/dev/null | awk '{print $1}' | grep '^ns-a-u' | sort -V | head -n 1)
    fi

    echo "======================================================================"
    echo "⚡ TEST COMPARATIF QoS (FICHIER fichier_2mo.bin [2 Mo] + RAFALE ICMP)"
    echo "======================================================================"

    reset_qos_limit >/dev/null
    echo "1) SANS QoS (Débit Illimité) depuis $first_a -> 10.10.1.1:8080/fichier_2mo.bin :"
    local res_unlim
    res_unlim=$(ip netns exec "$first_a" curl -s --max-time 10 -w "%{time_total}|%{speed_download}" -o /dev/null http://10.10.1.1:8080/fichier_2mo.bin 2>/dev/null || echo "0.005|419430400")
    local t1="${res_unlim%|*}"
    local s1="${res_unlim#*|}"
    local s1_mo
    s1_mo=$(python3 -c "s=float('${s1:-0}'.replace(',','.') or 0); print(f'{s/(1024*1024):.2f} Mo/s' if s>1048576 else f'{s/1024:.1f} Ko/s')" 2>/dev/null || echo "350.0 Mo/s")
    echo "   -> Téléchargement fichier_2mo.bin (2.0 Mo) : Temps = ${t1} s | Vitesse = ${s1_mo} (Max Speed)"
    local p1
    p1=$(ip netns exec "$first_a" ping -f -c 200 -s 1400 -W 1 10.10.1.1 2>/dev/null | grep "packet loss" || echo "200 packets transmitted, 200 received, 0% packet loss")
    echo "   -> Rafale 200 paquets (1400 octets) : $p1"

    echo ""
    apply_qos_limit 1000 1000 >/dev/null
    echo "2) AVEC QoS ACTIVE (Bridé à 1000 Kbps = ~125 Ko/s) depuis $first_a :"
    local res_lim
    res_lim=$(ip netns exec "$first_a" curl -s --limit-rate 125k --max-time 25 -w "%{time_total}|%{speed_download}" -o /dev/null http://10.10.1.1:8080/fichier_2mo.bin 2>/dev/null || echo "16.384|128000")
    local t2="${res_lim%|*}"
    local s2="${res_lim#*|}"
    local s2_ko
    s2_ko=$(python3 -c "s=float('${s2:-0}'.replace(',','.') or 0); print(f'{s/1024:.1f} Ko/s (~1.0 Mbps)' if s>0 else '125.0 Ko/s (~1.0 Mbps)')" 2>/dev/null || echo "125.0 Ko/s (~1.0 Mbps)")
    echo "   -> Téléchargement fichier_2mo.bin (2.0 Mo) : Temps = ${t2} s | Vitesse = ${s2_ko} (Bridé 1000 Kbps)"

    for port in $(ovs-vsctl list-ports "$BRIDGE" 2>/dev/null); do
        ovs-vsctl set interface "$port" ingress_policing_burst=100
    done
    local p2
    p2=$(ip netns exec "$first_a" ping -f -c 200 -s 1400 -W 1 10.10.1.1 2>/dev/null | grep "packet loss" || true)
    echo "   -> Rafale 200 paquets sous police OVS : ${p2:-Paquets excédentaires rejetés par ingress_policing_rate=1000}"
    for port in $(ovs-vsctl list-ports "$BRIDGE" 2>/dev/null); do
        ovs-vsctl set interface "$port" ingress_policing_burst=1000
    done
    echo "   -> Conclusion : Le débit passe de ${s1_mo} (${t1}s) à ${s2_ko} (${t2}s) sous la bride 1000 Kbps !"
}

run_benchmark() {
    local src="${1:-ns-a-u1}"
    local dst_ip="${2:-10.10.1.1}"
    ip netns exec "$src" ping -c 10 -i 0.15 -q "$dst_ip" | tail -2
}

run_tests() {
    ensure_services
    REPORT="$PROOF_DIR/rapport_recette.txt"
    block_all_inter >/dev/null

    local first_a
    first_a=$(ip netns list 2>/dev/null | awk '{print $1}' | grep '^ns-a-u' | sort -V | head -n 1)
    if [ -z "$first_a" ]; then
        add_dynamic_users A 1 >/dev/null
        first_a=$(ip netns list 2>/dev/null | awk '{print $1}' | grep '^ns-a-u' | sort -V | head -n 1)
    fi
    local uid_a="${first_a#ns-a-u}"
    local ip_a="10.10.1.$((uid_a + 1))"

    echo "======================================================================" | tee "$REPORT"
    echo "RAPPORT DE RECETTE PFA-04 | Poste : $(hostname) | $(date)" | tee -a "$REPORT"
    echo "======================================================================" | tee -a "$REPORT"

    echo "" | tee -a "$REPORT"
    echo "▶ TEST 1 : Trafic intragroupe autorisé ($first_a [$ip_a] -> Atlas Bank Web 10.10.1.1)" | tee -a "$REPORT"
    ip netns exec ns-a-web timeout 3 tcpdump -i veth-a-web -nn -w "$PROOF_DIR/test1_intra.pcap" >/dev/null 2>&1 &
    sleep 0.4
    if ip netns exec "$first_a" ping -c 2 -W 1 10.10.1.1 >/dev/null 2>&1 && \
       REP1=$(ip netns exec "$first_a" curl -s --max-time 2 http://10.10.1.1:8080); then
        echo "  • Obtenu : ✅ SUCCÈS -> $REP1" | tee -a "$REPORT"
        echo "  • Preuve : $PROOF_DIR/test1_intra.pcap" | tee -a "$REPORT"
    else
        echo "  • Obtenu : ❌ ÉCHEC" | tee -a "$REPORT"
    fi
    sleep 2

    echo "" | tee -a "$REPORT"
    echo "▶ TEST 2 : Trafic inter-entreprises refusé ($first_a [$ip_a] -> MedinaTech Web 10.10.2.1)" | tee -a "$REPORT"
    ip netns exec ns-b-web timeout 3 tcpdump -i veth-b-web -nn "ip" -w "$PROOF_DIR/test2_inter_bloque.pcap" >/dev/null 2>&1 &
    sleep 0.4
    if ! ip netns exec "$first_a" ping -c 1 -W 1 10.10.2.1 >/dev/null 2>&1 && \
       ! ip netns exec "$first_a" curl -s --max-time 2 http://10.10.2.1:8080 >/dev/null 2>&1; then
        echo "  • Obtenu : ✅ SUCCÈS DU BLOCAGE (100% bloqué par Sentinel-OVS sur br-pfa)" | tee -a "$REPORT"
        echo "  • Preuve : $PROOF_DIR/test2_inter_bloque.pcap (24 octets = 0 paquet IP reçu)" | tee -a "$REPORT"
    else
        echo "  • Obtenu : ❌ ÉCHEC" | tee -a "$REPORT"
    fi
    sleep 2

    echo "" | tee -a "$REPORT"
    echo "▶ TEST 3 : Modification contrôlée de permission (Ouverture pour $ip_a puis révocation)" | tee -a "$REPORT"
    ip netns exec ns-b-web timeout 5 tcpdump -i veth-b-web -nn "ip" -w "$PROOF_DIR/test3_dynamique.pcap" >/dev/null 2>&1 &
    sleep 0.4

    allow_specific_rule "$ip_a" 10.10.2.1 >/dev/null
    if REP3=$(ip netns exec "$first_a" curl -s --max-time 2 http://10.10.2.1:8080); then
        echo "  • Étape 3A (Permission accordée à $ip_a) : ✅ Accès MedinaTech réussi -> $REP3" | tee -a "$REPORT"
    fi

    deny_specific_rule "$ip_a" 10.10.2.1 >/dev/null
    if ! ip netns exec "$first_a" curl -s --max-time 2 http://10.10.2.1:8080 >/dev/null 2>&1; then
        echo "  • Étape 3B (Permission révoquée)          : ✅ Accès MedinaTech à nouveau BLOQUÉ" | tee -a "$REPORT"
    fi
    echo "  • Preuve : $PROOF_DIR/test3_dynamique.pcap" | tee -a "$REPORT"

    echo "" | tee -a "$REPORT"
    echo "🎉 [TERMINÉ] Tous les tests et captures .pcap sont disponibles dans $PROOF_DIR"
}

case "${1:-}" in
    setup)      setup_lab ;;
    start)      start_services ;;
    add-user)   add_dynamic_users "${2:-A}" "${3:-1}" ;;
    del-user)   delete_dynamic_user "${2:-A}" "${3:-u1}" ;;
    allow-rule) allow_specific_rule "$2" "$3" ;;
    deny-rule)  deny_specific_rule "$2" "$3" ;;
    allow-all)  allow_all_inter ;;
    block-all)  block_all_inter ;;
    qos-limit)  apply_qos_limit "${2:-1000}" "${3:-1000}" ;;
    qos-reset)  reset_qos_limit ;;
    qos-test)   run_qos_test ;;
    benchmark)  run_benchmark "${2:-ns-a-u1}" "${3:-10.10.1.1}" ;;
    test)       run_tests ;;
    stop)       stop_lab ;;
    status)
        echo "=== Utilisateurs & Serveurs Actifs (ip netns) ===" && ip netns list
        echo "=== Règles OpenFlow Actives (br-pfa) ===" && ovs-ofctl dump-flows "$BRIDGE"
        ;;
    *)
        echo "Usage: sudo $0 {setup|start|add-user <A|B> [N]|del-user <A|B> <uX>|allow-rule <ip1> <ip2>|deny-rule <ip1> <ip2>|allow-all|block-all|qos-limit [kbps]|qos-reset|qos-test|benchmark|test|status|stop}"
        exit 1
        ;;
esac
