------------------------------ MODULE Preemption ------------------------------
(* W6: Modelo TLA+ para verificar invariantes de preempción dueño-primero.

Invariantes:
- NoPausedNonInterruptible: una VM no interrumpible nunca está pausada
- PausedImpliesSuspendAcked: una VM solo está pausada si hubo un ack de suspend exitoso
- NoBillWhilePaused: las horas en paused no se cobran (capturado por BILLABLE)

Variables:
- vmState: estado de la VM (running, paused, etc.)
- vmInterruptible: si la VM es interrumpible
- ownerActive: si el dueño del nodo está activo
- suspendAcked: si el suspend fue confirmado por el agente
- resumeAcked: si el resume fue confirmado

La regla W1: primero el efecto físico (suspend/resume), después el ledger.
*)

EXTENDS Integers, Sequences, TLC

CONSTANTS
    VMIds,              \* Conjunto de IDs de VM
    BugNoAckCheck       \* TRUE para simular el bug de marcar paused sin ack

VARIABLES
    vmState,            \* vmState[vm] \in {"running", "paused", "stopped", "deleted"}
    vmInterruptible,    \* vmInterruptible[vm] \in BOOLEAN
    ownerActive,        \* El dueño está activo
    suspendPending,     \* suspendPending[vm]: hay un comando suspend pendiente
    suspendAcked,       \* suspendAcked[vm]: el suspend fue confirmado
    resumePending,      \* resumePending[vm]: hay un comando resume pendiente
    resumeAcked,        \* resumeAcked[vm]: el resume fue confirmado
    billed              \* billed[vm]: el billing cobró mientras estaba en este estado

vars == <<vmState, vmInterruptible, ownerActive, suspendPending, suspendAcked,
          resumePending, resumeAcked, billed>>

TypeOK ==
    /\ vmState \in [VMIds -> {"running", "paused", "stopped", "deleted"}]
    /\ vmInterruptible \in [VMIds -> BOOLEAN]
    /\ ownerActive \in BOOLEAN
    /\ suspendPending \in [VMIds -> BOOLEAN]
    /\ suspendAcked \in [VMIds -> BOOLEAN]
    /\ resumePending \in [VMIds -> BOOLEAN]
    /\ resumeAcked \in [VMIds -> BOOLEAN]
    /\ billed \in [VMIds -> BOOLEAN]

Init ==
    /\ vmState = [v \in VMIds |-> "running"]
    /\ vmInterruptible \in [VMIds -> BOOLEAN]  \* arbitrario
    /\ ownerActive = FALSE
    /\ suspendPending = [v \in VMIds |-> FALSE]
    /\ suspendAcked = [v \in VMIds |-> FALSE]
    /\ resumePending = [v \in VMIds |-> FALSE]
    /\ resumeAcked = [v \in VMIds |-> FALSE]
    /\ billed = [v \in VMIds |-> FALSE]

(* El dueño se activa: encola suspend para VMs interrumpibles running *)
OwnerActivates ==
    /\ ownerActive = FALSE
    /\ ownerActive' = TRUE
    /\ suspendPending' = [v \in VMIds |->
        IF vmInterruptible[v] /\ vmState[v] = "running"
        THEN TRUE
        ELSE suspendPending[v]]
    /\ UNCHANGED <<vmState, vmInterruptible, suspendAcked, resumePending, resumeAcked, billed>>

(* El dueño se desactiva: encola resume para VMs interrumpibles pausadas *)
OwnerDeactivates ==
    /\ ownerActive = TRUE
    /\ ownerActive' = FALSE
    /\ resumePending' = [v \in VMIds |->
        IF vmInterruptible[v] /\ vmState[v] = "paused"
        THEN TRUE
        ELSE resumePending[v]]
    /\ UNCHANGED <<vmState, vmInterruptible, suspendPending, suspendAcked, resumeAcked, billed>>

(* El agente ejecuta el suspend y hace ack *)
AgentAcksSuspend(vm) ==
    /\ suspendPending[vm]
    /\ vmState[vm] = "running"
    /\ vmInterruptible[vm]  \* Defensa en profundidad
    /\ suspendPending' = [suspendPending EXCEPT ![vm] = FALSE]
    /\ suspendAcked' = [suspendAcked EXCEPT ![vm] = TRUE]
    (* Regla W1: primero el efecto físico, después el ledger *)
    /\ vmState' = [vmState EXCEPT ![vm] = "paused"]
    /\ UNCHANGED <<vmInterruptible, ownerActive, resumePending, resumeAcked, billed>>

(* BUG: marcar paused ANTES del ack (viola W1) *)
BuggyPausedBeforeAck(vm) ==
    /\ BugNoAckCheck
    /\ suspendPending[vm]
    /\ vmState[vm] = "running"
    /\ vmInterruptible[vm]
    (* El bug: marca paused sin esperar el ack *)
    /\ vmState' = [vmState EXCEPT ![vm] = "paused"]
    /\ UNCHANGED <<vmInterruptible, ownerActive, suspendPending, suspendAcked,
                   resumePending, resumeAcked, billed>>

(* El agente ejecuta el resume y hace ack *)
AgentAcksResume(vm) ==
    /\ resumePending[vm]
    /\ vmState[vm] = "paused"
    /\ vmInterruptible[vm]
    /\ resumePending' = [resumePending EXCEPT ![vm] = FALSE]
    /\ resumeAcked' = [resumeAcked EXCEPT ![vm] = TRUE]
    /\ vmState' = [vmState EXCEPT ![vm] = "running"]
    /\ UNCHANGED <<vmInterruptible, ownerActive, suspendPending, suspendAcked, billed>>

(* El billing cobra solo a VMs running *)
BillingTick(vm) ==
    /\ vmState[vm] = "running"
    /\ billed' = [billed EXCEPT ![vm] = TRUE]
    /\ UNCHANGED <<vmState, vmInterruptible, ownerActive, suspendPending, suspendAcked,
                   resumePending, resumeAcked>>

(* Resetear billed para verificar que no se cobra en paused *)
ResetBilled(vm) ==
    /\ billed' = [billed EXCEPT ![vm] = FALSE]
    /\ UNCHANGED <<vmState, vmInterruptible, ownerActive, suspendPending, suspendAcked,
                   resumePending, resumeAcked>>

Next ==
    \/ OwnerActivates
    \/ OwnerDeactivates
    \/ \E vm \in VMIds:
        \/ AgentAcksSuspend(vm)
        \/ AgentAcksResume(vm)
        \/ BillingTick(vm)
        \/ ResetBilled(vm)
        \/ BuggyPausedBeforeAck(vm)

Spec == Init /\ [][Next]_vars /\ WF_vars(Next)

-----------------------------------------------------------------------------
(* INVARIANTES *)

(* Una VM no interrumpible NUNCA está pausada *)
NoPausedNonInterruptible ==
    \A vm \in VMIds:
        vmState[vm] = "paused" => vmInterruptible[vm]

(* Una VM solo está pausada si hubo un ack de suspend exitoso *)
(* Esto captura la regla W1: primero el efecto físico, después el ledger *)
PausedImpliesSuspendAcked ==
    \A vm \in VMIds:
        vmState[vm] = "paused" => suspendAcked[vm]

(* No se cobra mientras está pausado - el billing solo corre en running *)
(* En el modelo, esto se verifica observando que BillingTick solo aplica a running.
   El invariante verifica que BillingTick nunca corre sobre una VM pausada.
   En la práctica esto es imposible porque BillingTick requiere vmState = "running". *)
NoBillWhilePausedEnabled ==
    \A vm \in VMIds:
        vmState[vm] = "paused" => ~ENABLED BillingTick(vm)

=============================================================================
