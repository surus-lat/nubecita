#!/bin/bash
# Mutantes W7: cada mutación debe ser MATADA por los tests
set -e
set +e  # cada mutante reporta; no cortar en el primero

cd "$(dirname "$0")/.."
PYTHON=/tmp/nubevenv/bin/python

echo "=== Mutantes W7 ==="

run_test() {
    local name="$1"
    # Run specific tests that should catch this mutant
    CLOUDAPI_DB=/tmp/mut-$$.db FED_INSTANCE_KEY_FILE=/tmp/mut-$$.key FED_ALLOW_HTTP_FOR_TESTS=1 \
        $PYTHON -m pytest test_w7.py test_w7_e2e.py -x -q 2>/dev/null
    return $?
}

mutant() {
    local name="$1"
    local file="$2"
    local orig="$3"
    local mut="$4"
    
    echo -n "$name: "
    
    # Apply mutation
    cp "$file" "$file.mutbak"
    sed -i "s|$orig|$mut|g" "$file"
    if cmp -s "$file" "$file.mutbak"; then echo "NO-APLICADO (BAD)"; rm -f "$file.mutbak"; return 1; fi
    
    # Run tests
    if run_test "$name"; then
        echo "SOBREVIVE (BAD)"
        # Revert
        mv "$file.mutbak" "$file"
        return 1
    else
        echo "MATADO"
        # Revert
        mv "$file.mutbak" "$file"
        return 0
    fi
}

run_test_w72() {
    local name="$1"
    CLOUDAPI_DB=/tmp/mut-$$.db FED_INSTANCE_KEY_FILE=/tmp/mut-$$.key FED_ALLOW_HTTP_FOR_TESTS=1 \
        timeout 300 $PYTHON -m pytest test_w72.py test_w73.py -x -q 2>/dev/null
    return $?
}

mutant_w72() {
    local name="$1"
    local file="$2"
    local orig="$3"
    local mut="$4"

    echo -n "$name: "

    # Apply mutation
    cp "$file" "$file.mutbak"
    sed -i "s|$orig|$mut|g" "$file"
    if cmp -s "$file" "$file.mutbak"; then echo "NO-APLICADO (BAD)"; rm -f "$file.mutbak"; return 1; fi

    # Run tests
    if run_test_w72 "$name"; then
        echo "SOBREVIVE (BAD)"
        # Revert
        mv "$file.mutbak" "$file"
        return 1
    else
        echo "MATADO"
        # Revert
        mv "$file.mutbak" "$file"
        return 0
    fi
}

echo "=== Mutantes W7.2 ==="

# W7.2-1: sin chequeo de credits vs esperado

# 1. No verificar firma
mutant "no verificar firma" \
    "app.py" \
    "if not federation.verify_signature(public_key, msg, signature):" \
    "if False and not federation.verify_signature(public_key, msg, signature):"

# 2. No chequear nonce
mutant "no chequear nonce" \
    "app.py" \
    'raise HTTPException(401, "nonce repetido (posible replay)")' \
    'pass  # nonce repetido (posible replay)'

# 3. Scheduler acepta no-interrumpible en federado
mutant "scheduler acepta no-interrumpible en federado" \
    "scheduler.py" \
    'if c.labels.get("origin") == "federated" and not req.interruptible:' \
    'if False and c.labels.get("origin") == "federated" and not req.interruptible:'

# 4. Delegación no idempotente
mutant "delegacion no idempotente" \
    "app.py" \
    "# Idempotente: devolver la delegación existente" \
    "pass  # NO idempotente"

# 5. Ledger sin chequeo de seq
mutant "ledger sin chequeo de seq" \
    "app.py" \
    'if body.seq != expected_seq:' \
    'if False and body.seq != expected_seq:'

# 6. Provider ignora max_debt
mutant_w72 "provider ignora max_debt" \
    "app.py" \
    'if total_debt > peer_row\["max_debt_credits"\]:' \
    'if False and total_debt > peer_row["max_debt_credits"]:'

# 7. Consumer acepta ssh_reach sin validar
mutant "consumer acepta ssh_reach sin validar" \
    "federation.py" \
    "if ip.is_loopback or ip.is_link_local or ip.is_multicast or ip.is_unspecified:" \
    "if False and (ip.is_loopback or ip.is_link_local or ip.is_multicast or ip.is_unspecified):"

# 8. Peer opera delegación ajena (ownership check)
mutant "peer opera delegacion ajena" \
    "app.py" \
    '"SELECT \* FROM fed_delegations WHERE delegation_id=[?] AND peer_id=[?]"' \
    '"SELECT * FROM fed_delegations WHERE delegation_id=? AND (peer_id=? OR 1=1)"'

# ═══════════════════════════════════════════════════════════════════════════
# W7.1: Mutantes adicionales
# ═══════════════════════════════════════════════════════════════════════════

run_test_w71() {
    local name="$1"
    CLOUDAPI_DB=/tmp/mut-$$.db FED_INSTANCE_KEY_FILE=/tmp/mut-$$.key FED_ALLOW_HTTP_FOR_TESTS=1 \
        timeout 180 $PYTHON test_w71.py -v 2>/dev/null
    return $?
}

mutant_w71() {
    local name="$1"
    local file="$2"
    local orig="$3"
    local mut="$4"

    echo -n "$name: "

    # Apply mutation
    cp "$file" "$file.mutbak"
    sed -i "s|$orig|$mut|g" "$file"
    if cmp -s "$file" "$file.mutbak"; then echo "NO-APLICADO (BAD)"; rm -f "$file.mutbak"; return 1; fi

    # Run tests
    if run_test_w71 "$name"; then
        echo "SOBREVIVE (BAD)"
        # Revert
        mv "$file.mutbak" "$file"
        return 1
    else
        echo "MATADO"
        # Revert
        mv "$file.mutbak" "$file"
        return 0
    fi
}

echo "=== Mutantes W7.1 ==="

# W7.1-1: federated fuera de _PROVIDER_KINDS (implemented=False)
mutant_w71 "federated fuera de PROVIDER_KINDS" \
    "app.py" \
    '_PROVIDER_KINDS\["federated"\] = FederatedDriver' \
    '# MUTADO: _PROVIDER_KINDS["federated"] = FederatedDriver'

# W7.1-2: consumer acepta respuesta sin firma
# (removido 'acepta respuesta sin firma': equivalente, verify_signature(None) igual rechaza)
mutant_w72 "consumer no verifica firma de la respuesta" \
    "drivers/federated.py" \
    'if not fed.verify_signature(peer\["public_key"\], msg, resp_sig):' \
    'if False and not fed.verify_signature(peer["public_key"], msg, resp_sig):'

# W7.1-3: consumer no verifica firma del UsageReport
mutant_w71 "consumer no verifica firma UsageReport" \
    "app.py" \
    'if not federation.verify_signature(peer_row\["public_key"\], entry_hash.encode(), body.signature):' \
    'if False and not federation.verify_signature(peer_row["public_key"], entry_hash.encode(), body.signature):'

# W7.1-4: consumer no verifica prev_hash
mutant_w71 "consumer no verifica prev_hash" \
    "app.py" \
    'if body.prev_hash != expected_prev:' \
    'if False and body.prev_hash != expected_prev:'

# W7.1-5: refresco no refleja paused
mutant_w71 "refresco no refleja paused" \
    "app.py" \
    'elif remote_status == "paused" and local_status == "running":' \
    'elif False and remote_status == "paused" and local_status == "running":'

# W7.1-6: par muerto no falla la VM
mutant_w71 "par muerto no falla VM" \
    "app.py" \
    "if age > FED_PEER_DEAD_SECONDS:" \
    "if False and age > FED_PEER_DEAD_SECONDS:"

# W7.1-7: tope de deuda con >= sin costo nuevo
mutant_w72 "tope deuda sin costo estimado" \
    "app.py" \
    'total_debt = ledger_debt + live_cost + estimated_cost' \
    'total_debt = ledger_debt + live_cost'

echo "=== Fin mutantes W7.1 ==="

# ═══════════════════════════════════════════════════════════════════════════
# W7.2: Mutantes adicionales para cierre de cold review
# ═══════════════════════════════════════════════════════════════════════════

mutant_w72 "sin chequeo credits vs esperado" \
    "app.py" \
    'if body.credits > max_allowed:' \
    'if False and body.credits > max_allowed:'

# W7.2-2: respuesta sin binding al request_nonce (formato viejo)
mutant_w72 "respuesta sin binding al request_nonce" \
    "federation.py" \
    'msg = f"response\\n{method}\\n{path}\\n{request_nonce}\\n{date}\\n{nonce}\\n{body_hash}".encode()' \
    'msg = f"response\\n{date}\\n{nonce}\\n{body_hash}".encode()'

# W7.2-3: deuda sin delegaciones vivas
mutant_w72 "deuda sin delegaciones vivas" \
    "app.py" \
    'total_debt = ledger_debt + live_cost + estimated_cost' \
    'total_debt = ledger_debt + estimated_cost'

# W7.2-4: sin BEGIN IMMEDIATE en la delegación (ya está, solo verificar que se usa)
# Este mutante se verifica por el test de ráfaga

# W7.2-5: sin limpieza al volver el par
mutant_w72 "sin limpieza al volver par" \
    "app.py" \
    "await _cleanup_orphaned_delegations(log)" \
    "pass  # skip cleanup"

# W7.2-6: ssh_keys sin sanitizar
mutant_w72 "ssh_keys sin sanitizar" \
    "app.py" \
    '"ssh_keys": _sanitize_ssh_keys(body.ssh_keys),' \
    '"ssh_keys": body.ssh_keys,'

# W7.2-7: role sin validar (provider puede crear delegación)
mutant_w72 "role sin validar" \
    "app.py" \
    'if peer_row\["role"\] not in ("consumer", "both"):' \
    'if False and peer_row["role"] not in ("consumer", "both"):'

# W7.2-8: share_enabled sin validar
mutant_w72 "share_enabled sin validar" \
    "app.py" \
    'if not peer_row\["share_enabled"\]:' \
    'if False and not peer_row["share_enabled"]:'

# W7.2-9: max_cpu sin validar
mutant_w72 "max_cpu sin validar" \
    "app.py" \
    'if peer_row\["max_cpu"\] and body.cpu > peer_row\["max_cpu"\]:' \
    'if False and peer_row["max_cpu"] and body.cpu > peer_row["max_cpu"]:'

echo "=== Fin mutantes W7.2 ==="
