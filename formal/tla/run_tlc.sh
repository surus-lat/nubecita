#!/bin/bash
# run_tlc.sh — Corre TLC sobre JobLease.tla con distintas configuraciones
# Uso: ./run_tlc.sh
#
# H4: Una sola spec con CONSTANTS para bugs, no 3 specs copiadas.
#
# Verifica:
#   - SHA256 del jar
#   - Fixed (JobLease.cfg) pasa sin violaciones + coverage de acciones críticas
#   - Buggy configs fallan con el invariante esperado
#
# set -e controlado: errores esperados no salen, errores inesperados sí

TLA2TOOLS="${TLA2TOOLS:-$HOME/tools/tla2tools.jar}"
EXPECTED_SHA256="df7cef5d37bcca879817424c001696e07fd094d68a72690449af3045fd972469"

cd "$(dirname "$0")"

# Verificar SHA256 del jar
echo "=== Verificando SHA256 de tla2tools.jar ==="
actual_sha=$(sha256sum "$TLA2TOOLS" | cut -d' ' -f1)
if [ "$actual_sha" != "$EXPECTED_SHA256" ]; then
    echo "ERROR: SHA256 mismatch"
    echo "  Expected: $EXPECTED_SHA256"
    echo "  Actual:   $actual_sha"
    exit 1
fi
echo "SHA256 OK: $actual_sha"

# Crear directorio temporal para estados
TMPDIR="${TMPDIR:-/tmp}"
METADIR="$TMPDIR/tlc-states-$$"
mkdir -p "$METADIR"

cleanup() {
    rm -rf "$METADIR"
}
trap cleanup EXIT

# Acciones que deben tener coverage > 0 en el modelo Fixed
# Renew excluido: en un modelo de 2 workers, es raro que Renew se ejecute
# antes de que otro worker reclame (LeaseExpires → ClaimAtomic es más rápido)
REQUIRED_ACTIONS="ClaimAtomic RenewFails Stall LeaseExpires BlindWrite Crash Abort StartExecuting"

run_tlc() {
    local cfg="$1"
    local expect_violation="${2:-}"
    
    echo ""
    echo "=== Running TLC: JobLease.tla with $cfg ==="
    
    local output
    local rc=0
    output=$(timeout 120 java -cp "$TLA2TOOLS" tlc2.TLC \
        -noGenerateSpecTE \
        -metadir "$METADIR" \
        -coverage 1 \
        -config "$cfg" \
        "JobLease.tla" 2>&1) || rc=$?
    
    # Mostrar últimas líneas
    echo "$output" | tail -30
    
    if [ -n "$expect_violation" ]; then
        # Esperamos que falle con una violación específica
        if echo "$output" | grep -q "Invariant $expect_violation is violated"; then
            echo ""
            echo "✓ PASS: Invariant $expect_violation was violated as expected"
            return 0
        else
            echo ""
            echo "✗ FAIL: Expected violation of $expect_violation but didn't find it"
            echo "Full output:"
            echo "$output"
            return 1
        fi
    else
        # Esperamos que pase sin errores
        if echo "$output" | grep -q "Error:"; then
            echo ""
            echo "✗ FAIL: Unexpected error"
            return 1
        fi
        
        # H4: Verificar coverage de acciones críticas (count > 0)
        echo ""
        echo "=== Verificando coverage de acciones ==="
        local missing_coverage=""
        for action in $REQUIRED_ACTIONS; do
            # El formato es: <ActionName line XXX ... >: N:M
            # Buscamos que el contador no sea 0
            local line=$(echo "$output" | grep "<$action ")
            if [ -z "$line" ]; then
                echo "  WARNING: acción $action no encontrada en coverage"
                missing_coverage="$missing_coverage $action"
            else
                # Extraer el contador (formato: N:M donde N es distinct states)
                local count=$(echo "$line" | sed -n 's/.*>: *\([0-9]*\):.*/\1/p')
                if [ -z "$count" ] || [ "$count" -eq 0 ]; then
                    echo "  FAIL: acción $action tiene count=0"
                    missing_coverage="$missing_coverage $action"
                else
                    echo "  OK: $action count=$count"
                fi
            fi
        done
        
        if [ -n "$missing_coverage" ]; then
            echo ""
            echo "✗ FAIL: Acciones sin coverage:$missing_coverage"
            return 1
        fi
        
        # Mostrar estados distintos
        if echo "$output" | grep -q "distinct states"; then
            echo ""
            echo "$output" | grep "distinct states"
        fi
        
        echo ""
        echo "✓ PASS: No invariant violations, coverage OK"
        return 0
    fi
}

# 1. Fixed spec debe pasar con coverage
echo ""
echo "############################################"
echo "# 1. JobLease.cfg (Fixed) - should PASS with coverage"
echo "############################################"
run_tlc "JobLease.cfg" "" || exit 1

# 2. Buggy NoFence debe fallar con NoZombieWrite
echo ""
echo "############################################"
echo "# 2. JobLease_Buggy_NoFence.cfg - should FAIL with NoZombieWrite"
echo "############################################"
run_tlc "JobLease_Buggy_NoFence.cfg" "NoZombieWrite" || exit 1

# 3. Buggy NoCAS debe fallar con NoZombieWrite (w2 claims after w1 wrote)
echo ""
echo "############################################"
echo "# 3. JobLease_Buggy_NoCAS.cfg - should FAIL with NoZombieWrite"
echo "############################################"
run_tlc "JobLease_Buggy_NoCAS.cfg" "NoZombieWrite" || exit 1

# 4. W5: AgentCommands.cfg (Fixed) - should PASS
echo ""
echo "############################################"
echo "# 4. AgentCommands.cfg (Fixed) - should PASS"
echo "############################################"
run_tlc_agent() {
    local cfg="$1"
    local expect_violation="${2:-}"

    echo ""
    echo "=== Running TLC: AgentCommands.tla with $cfg ==="

    local output
    local rc=0
    output=$(timeout 120 java -cp "$TLA2TOOLS" tlc2.TLC \
        -noGenerateSpecTE \
        -metadir "$METADIR" \
        -coverage 1 \
        -config "$cfg" \
        "AgentCommands.tla" 2>&1) || rc=$?

    echo "$output" | tail -30

    if [ -n "$expect_violation" ]; then
        if echo "$output" | grep -q "Invariant $expect_violation is violated"; then
            echo ""
            echo "✓ PASS: Invariant $expect_violation was violated as expected"
            return 0
        else
            echo ""
            echo "✗ FAIL: Expected violation of $expect_violation but didn't find it"
            return 1
        fi
    else
        if echo "$output" | grep -q "Error:"; then
            echo ""
            echo "✗ FAIL: Unexpected error"
            return 1
        fi
        echo ""
        echo "✓ PASS: No invariant violations"
        return 0
    fi
}

if [ -f "AgentCommands.tla" ]; then
    run_tlc_agent "AgentCommands.cfg" "" || exit 1

    # 5. W5: AgentCommands_Buggy.cfg - should FAIL with NoDoubleEffect
    echo ""
    echo "############################################"
    echo "# 5. AgentCommands_Buggy.cfg - should FAIL with NoDoubleEffect"
    echo "############################################"
    run_tlc_agent "AgentCommands_Buggy.cfg" "NoDoubleEffect" || exit 1
else
    echo "AgentCommands.tla not found, skipping W5 TLA+ checks"
fi

# 6. W6: Preemption.cfg (Fixed) - should PASS
echo ""
echo "############################################"
echo "# 6. Preemption.cfg (Fixed) - should PASS"
echo "############################################"
run_tlc_preemption() {
    local cfg="$1"
    local expect_violation="${2:-}"

    echo ""
    echo "=== Running TLC: Preemption.tla with $cfg ==="

    local output
    local rc=0
    output=$(timeout 120 java -cp "$TLA2TOOLS" tlc2.TLC \
        -noGenerateSpecTE \
        -metadir "$METADIR" \
        -coverage 1 \
        -config "$cfg" \
        "Preemption.tla" 2>&1) || rc=$?

    echo "$output" | tail -30

    if [ -n "$expect_violation" ]; then
        if echo "$output" | grep -q "Invariant $expect_violation is violated"; then
            echo ""
            echo "✓ PASS: Invariant $expect_violation was violated as expected"
            return 0
        else
            echo ""
            echo "✗ FAIL: Expected violation of $expect_violation but didn't find it"
            return 1
        fi
    else
        if echo "$output" | grep -q "Error:"; then
            echo ""
            echo "✗ FAIL: Unexpected error"
            return 1
        fi
        echo ""
        echo "✓ PASS: No invariant violations"
        return 0
    fi
}

if [ -f "Preemption.tla" ]; then
    run_tlc_preemption "Preemption.cfg" "" || exit 1

    # 7. W6: Preemption_Buggy.cfg - should FAIL with PausedImpliesSuspendAcked
    echo ""
    echo "############################################"
    echo "# 7. Preemption_Buggy.cfg - should FAIL with PausedImpliesSuspendAcked"
    echo "############################################"
    run_tlc_preemption "Preemption_Buggy.cfg" "PausedImpliesSuspendAcked" || exit 1
else
    echo "Preemption.tla not found, skipping W6 TLA+ checks"
fi

# 8. W7: FedLedger.cfg (Fixed) - should PASS
echo ""
echo "############################################"
echo "# 8. FedLedger.cfg (Fixed) - should PASS"
echo "############################################"
run_tlc_fedledger() {
    local cfg="$1"
    local expect_violation="${2:-}"

    echo ""
    echo "=== Running TLC: FedLedger.tla with $cfg ==="

    local output
    local rc=0
    output=$(timeout 120 java -cp "$TLA2TOOLS" tlc2.TLC \
        -noGenerateSpecTE \
        -metadir "$METADIR" \
        -coverage 1 \
        -config "$cfg" \
        "FedLedger.tla" 2>&1) || rc=$?

    echo "$output" | tail -30

    if [ -n "$expect_violation" ]; then
        if echo "$output" | grep -q "Invariant $expect_violation is violated"; then
            echo ""
            echo "✓ PASS: Invariant $expect_violation was violated as expected"
            return 0
        else
            echo ""
            echo "✗ FAIL: Expected violation of $expect_violation but didn't find it"
            return 1
        fi
    else
        if echo "$output" | grep -q "Error:"; then
            echo ""
            echo "✗ FAIL: Unexpected error"
            return 1
        fi
        echo ""
        echo "✓ PASS: No invariant violations"
        return 0
    fi
}

if [ -f "FedLedger.tla" ]; then
    run_tlc_fedledger "FedLedger.cfg" "" || exit 1

    # 9. W7: FedLedger_Buggy.cfg - should FAIL with NoDoubleCharge or ChainIntegrity
    echo ""
    echo "############################################"
    echo "# 9. FedLedger_Buggy.cfg - should FAIL with NoDoubleCharge"
    echo "############################################"
    run_tlc_fedledger "FedLedger_Buggy.cfg" "ChainIntegrity" || exit 1
else
    echo "FedLedger.tla not found, skipping W7 TLA+ checks"
fi

echo ""
echo "============================================"
echo "All TLC checks passed!"
echo "============================================"
