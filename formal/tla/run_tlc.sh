#!/bin/bash
# run_tlc.sh — Corre TLC sobre las specs de JobLease
# Uso: ./run_tlc.sh
#
# Verifica:
#   - SHA256 del jar
#   - Fixed (JobLease.cfg) pasa sin violaciones
#   - Buggy configs fallan con el invariante esperado

set -e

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

run_tlc() {
    local spec="$1"
    local cfg="$2"
    local expect_violation="${3:-}"
    
    echo ""
    echo "=== Running TLC: $spec with $cfg ==="
    
    local output
    local rc=0
    output=$(timeout 60 java -cp "$TLA2TOOLS" tlc2.TLC \
        -noGenerateSpecTE \
        -metadir "$METADIR" \
        -coverage 1 \
        -config "$cfg" \
        "$spec" 2>&1) || rc=$?
    
    echo "$output" | tail -20
    
    if [ -n "$expect_violation" ]; then
        # Esperamos que falle con una violación específica
        if echo "$output" | grep -q "Invariant $expect_violation is violated"; then
            echo "✓ PASS: Invariant $expect_violation was violated as expected"
            return 0
        else
            echo "✗ FAIL: Expected violation of $expect_violation but didn't find it"
            echo "Full output:"
            echo "$output"
            return 1
        fi
    else
        # Esperamos que pase sin errores
        if [ $rc -eq 0 ]; then
            # Verificar que se ejercitaron las acciones críticas
            for action in Renew RenewFails Stall Crash; do
                if echo "$output" | grep -q "<$action"; then
                    echo "  Coverage: $action covered"
                fi
            done
            
            # Mostrar estados distintos
            if echo "$output" | grep -q "distinct states"; then
                echo "$output" | grep "distinct states"
            fi
            
            echo "✓ PASS: No invariant violations"
            return 0
        else
            echo "✗ FAIL: TLC returned non-zero exit code ($rc)"
            return 1
        fi
    fi
}

# 1. Fixed spec debe pasar
echo ""
echo "############################################"
echo "# 1. JobLease.tla (Fixed) - should PASS"
echo "############################################"
run_tlc "JobLease.tla" "JobLease.cfg" ""

# 2. Buggy NoCAS debe fallar con AtMostOneExecutor
echo ""
echo "############################################"
echo "# 2. JobLease_Buggy_NoCAS.tla - should FAIL with AtMostOneExecutor"
echo "############################################"
run_tlc "JobLease_Buggy_NoCAS.tla" "JobLease_Buggy_NoCAS.cfg" "AtMostOneExecutor"

# 3. Buggy NoOwnerCheck debe fallar con OnlyHolderWrites
echo ""
echo "############################################"
echo "# 3. JobLease_Buggy_NoOwnerCheck.tla - should FAIL with OnlyHolderWrites"
echo "############################################"
run_tlc "JobLease_Buggy_NoOwnerCheck.tla" "JobLease_Buggy_NoOwnerCheck.cfg" "OnlyHolderWrites"

echo ""
echo "============================================"
echo "All TLC checks passed!"
echo "============================================"
