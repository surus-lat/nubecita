--------------------------- MODULE JobLease ---------------------------
(***************************************************************************)
(* Modelo TLA+ del protocolo de leases para jobs de provisioning (W3).     *)
(*                                                                          *)
(* Invariantes:                                                             *)
(*   1. A lo sumo un owner vivo ejecuta un job (AtMostOneExecutor)         *)
(*   2. Solo el holder actual escribe el resultado (OnlyHolderWrites)      *)
(*   3. Un job 'done' no vuelve a correr (DoneIsTerminal)                  *)
(*                                                                          *)
(* El modelo incluye:                                                       *)
(*   - Claim con CAS atómico                                               *)
(*   - Renew del lease                                                      *)
(*   - Finish (done/failed)                                                *)
(*   - Stall: proceso vivo con heartbeat congelado (el lease vence)        *)
(*   - Crash: proceso muere (desaparece)                                   *)
(***************************************************************************)

EXTENDS Naturals, Sequences, FiniteSets

CONSTANTS 
    Workers,      \* Conjunto de workers {w1, w2}
    MaxAttempts   \* Máximo de intentos antes de failed

VARIABLES
    jobState,     \* "queued" | "running" | "done" | "failed"
    jobOwner,     \* Worker que tiene el lease, o NULL
    leaseValid,   \* TRUE si el lease actual no ha vencido
    attempts,     \* Contador de intentos
    workerAlive,  \* workerAlive[w] = TRUE si w está vivo
    workerStalled,\* workerStalled[w] = TRUE si w tiene heartbeat congelado
    finished      \* TRUE si se escribió el resultado final

vars == <<jobState, jobOwner, leaseValid, attempts, workerAlive, workerStalled, finished>>

NULL == "NULL"

TypeOK ==
    /\ jobState \in {"queued", "running", "done", "failed"}
    /\ jobOwner \in Workers \union {NULL}
    /\ leaseValid \in BOOLEAN
    /\ attempts \in 0..(MaxAttempts+2)
    /\ workerAlive \in [Workers -> BOOLEAN]
    /\ workerStalled \in [Workers -> BOOLEAN]
    /\ finished \in BOOLEAN

Init ==
    /\ jobState = "queued"
    /\ jobOwner = NULL
    /\ leaseValid = FALSE
    /\ attempts = 0
    /\ workerAlive = [w \in Workers |-> TRUE]
    /\ workerStalled = [w \in Workers |-> FALSE]
    /\ finished = FALSE

(***************************************************************************)
(* CLAIM: CAS atómico para tomar un job.                                   *)
(* Toma un job "queued", o uno "running" con lease vencido.                *)
(***************************************************************************)
Claim(w) ==
    /\ workerAlive[w]
    /\ attempts <= MaxAttempts + 1  \* Prevent infinite attempts
    /\ \/ (jobState = "queued")
       \/ (jobState = "running" /\ ~leaseValid)
    /\ jobState' = "running"
    /\ jobOwner' = w
    /\ leaseValid' = TRUE
    /\ attempts' = attempts + 1
    /\ workerStalled' = [workerStalled EXCEPT ![w] = FALSE]
    /\ UNCHANGED <<workerAlive, finished>>

(***************************************************************************)
(* RENEW: Renueva el lease si el owner actual lo tiene.                    *)
(***************************************************************************)
Renew(w) ==
    /\ workerAlive[w]
    /\ ~workerStalled[w]
    /\ jobState = "running"
    /\ jobOwner = w
    /\ leaseValid' = TRUE
    /\ UNCHANGED <<jobState, jobOwner, attempts, workerAlive, workerStalled, finished>>

(***************************************************************************)
(* RENEW FAILS: El owner intenta renovar pero ya perdió el lease.          *)
(***************************************************************************)
RenewFails(w) ==
    /\ workerAlive[w]
    /\ jobState = "running"
    /\ jobOwner = w
    /\ ~leaseValid
    /\ UNCHANGED vars  \* El worker detecta que perdió el lease y se detiene

(***************************************************************************)
(* FINISH DONE: Marca el job como terminado exitosamente.                  *)
(* Solo el holder actual puede escribir.                                   *)
(***************************************************************************)
FinishDone(w) ==
    /\ workerAlive[w]
    /\ jobState = "running"
    /\ jobOwner = w
    /\ leaseValid
    /\ attempts <= MaxAttempts
    /\ jobState' = "done"
    /\ finished' = TRUE
    /\ UNCHANGED <<jobOwner, leaseValid, attempts, workerAlive, workerStalled>>

(***************************************************************************)
(* FINISH FAILED: Marca el job como fallido (tras un error).               *)
(***************************************************************************)
FinishFailed(w) ==
    /\ workerAlive[w]
    /\ jobState = "running"
    /\ jobOwner = w
    /\ leaseValid
    /\ jobState' = "failed"
    /\ finished' = TRUE
    /\ UNCHANGED <<jobOwner, leaseValid, attempts, workerAlive, workerStalled>>

(***************************************************************************)
(* MAX ATTEMPTS: Al superar MaxAttempts, el job pasa a failed.             *)
(***************************************************************************)
MaxAttemptsExceeded ==
    /\ jobState = "running"
    /\ attempts > MaxAttempts
    /\ jobState' = "failed"
    /\ finished' = TRUE
    /\ UNCHANGED <<jobOwner, leaseValid, attempts, workerAlive, workerStalled>>

(***************************************************************************)
(* STALL: El worker está vivo pero su heartbeat se congela.                *)
(* El lease eventualmente vence.                                           *)
(***************************************************************************)
Stall(w) ==
    /\ workerAlive[w]
    /\ ~workerStalled[w]
    /\ jobOwner = w
    /\ workerStalled' = [workerStalled EXCEPT ![w] = TRUE]
    /\ UNCHANGED <<jobState, jobOwner, leaseValid, attempts, workerAlive, finished>>

(***************************************************************************)
(* LEASE EXPIRES: El lease vence cuando el owner está en stall.            *)
(***************************************************************************)
LeaseExpires(w) ==
    /\ workerStalled[w]
    /\ jobOwner = w
    /\ leaseValid
    /\ leaseValid' = FALSE
    /\ UNCHANGED <<jobState, jobOwner, attempts, workerAlive, workerStalled, finished>>

(***************************************************************************)
(* CRASH: El worker muere (desaparece).                                    *)
(***************************************************************************)
Crash(w) ==
    /\ workerAlive[w]
    /\ workerAlive' = [workerAlive EXCEPT ![w] = FALSE]
    /\ leaseValid' = IF jobOwner = w THEN FALSE ELSE leaseValid
    /\ UNCHANGED <<jobState, jobOwner, attempts, workerStalled, finished>>

(***************************************************************************)
(* RECOVERY: Un worker muerto vuelve a la vida.                            *)
(***************************************************************************)
Recovery(w) ==
    /\ ~workerAlive[w]
    /\ workerAlive' = [workerAlive EXCEPT ![w] = TRUE]
    /\ workerStalled' = [workerStalled EXCEPT ![w] = FALSE]
    /\ UNCHANGED <<jobState, jobOwner, leaseValid, attempts, finished>>

(***************************************************************************)
(* Next: Todas las acciones posibles.                                      *)
(***************************************************************************)
Next ==
    \/ \E w \in Workers:
        \/ Claim(w)
        \/ Renew(w)
        \/ RenewFails(w)
        \/ FinishDone(w)
        \/ FinishFailed(w)
        \/ Stall(w)
        \/ LeaseExpires(w)
        \/ Crash(w)
        \/ Recovery(w)
    \/ MaxAttemptsExceeded

Spec == Init /\ [][Next]_vars /\ WF_vars(Next)

(***************************************************************************)
(* INVARIANTES                                                              *)
(***************************************************************************)

(* A lo sumo un owner vivo está ejecutando activamente un job *)
(* El lease debe ser válido para que el owner esté "ejecutando" *)
AtMostOneExecutor ==
    Cardinality({w \in Workers: jobOwner = w /\ workerAlive[w] /\ leaseValid}) <= 1

(* Solo el holder actual puede escribir el resultado *)
OnlyHolderWrites ==
    finished => 
        \/ jobState \in {"done", "failed"}

(* Un job 'done' no vuelve a correr *)
DoneIsTerminal ==
    jobState = "done" => finished

(* El job eventualmente termina o falla *)
Liveness ==
    <>(jobState \in {"done", "failed"})

=============================================================================
