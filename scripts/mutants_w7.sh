#!/bin/bash
# Mutantes W7: cada mutación debe ser MATADA por los tests
set -e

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
    sed -i "s|$orig|$mut|g" "$file"
    
    # Run tests
    if run_test "$name"; then
        echo "SOBREVIVE (BAD)"
        # Revert
        sed -i "s|$mut|$orig|g" "$file"
        return 1
    else
        echo "MATADO"
        # Revert
        sed -i "s|$mut|$orig|g" "$file"
        return 0
    fi
}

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
mutant "provider ignora max_debt" \
    "app.py" \
    'if balance\["total_credits"\] >= peer_row\["max_debt_credits"\]:' \
    'if False and balance\["total_credits"\] >= peer_row\["max_debt_credits"\]:'

# 7. Consumer acepta ssh_reach sin validar
mutant "consumer acepta ssh_reach sin validar" \
    "federation.py" \
    "if ip.is_loopback or ip.is_link_local or ip.is_multicast or ip.is_unspecified:" \
    "if False and (ip.is_loopback or ip.is_link_local or ip.is_multicast or ip.is_unspecified):"

# 8. Peer opera delegación ajena (ownership check)
mutant "peer opera delegacion ajena" \
    "app.py" \
    '"SELECT \* FROM fed_delegations WHERE delegation_id=\? AND peer_id=\?"' \
    '"SELECT * FROM fed_delegations WHERE delegation_id=?"'

echo "=== Fin mutantes W7 ==="
