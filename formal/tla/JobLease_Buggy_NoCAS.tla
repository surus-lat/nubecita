------------------------ MODULE JobLease_Buggy_NoCAS ------------------------
(***************************************************************************)
(* BUGGY: Claim sin CAS - lookup y update como acciones separadas.         *)
(* Dos owners pueden terminar corriendo el mismo job.                       *)
(***************************************************************************)

EXTENDS Naturals, Sequences, FiniteSets

CONSTANTS 
    Workers,
    MaxAttempts

VARIABLES
    jobState,
    jobOwner,
    leaseValid,
    attempts,
    workerAlive,
    workerStalled,
    finished,
    \* BUGGY: variable intermedia para simular read-modify-write separado
    pendingClaim  \* Worker que leyó "queued" pero aún no hizo el update

vars == <<jobState, jobOwner, leaseValid, attempts, workerAlive, workerStalled, finished, pendingClaim>>

NULL == "NULL"

TypeOK ==
    /\ jobState \in {"queued", "running", "done", "failed"}
    /\ jobOwner \in Workers \union {NULL}
    /\ leaseValid \in BOOLEAN
    /\ attempts \in 0..MaxAttempts+1
    /\ workerAlive \in [Workers -> BOOLEAN]
    /\ workerStalled \in [Workers -> BOOLEAN]
    /\ finished \in BOOLEAN
    /\ pendingClaim \in SUBSET Workers

Init ==
    /\ jobState = "queued"
    /\ jobOwner = NULL
    /\ leaseValid = FALSE
    /\ attempts = 0
    /\ workerAlive = [w \in Workers |-> TRUE]
    /\ workerStalled = [w \in Workers |-> FALSE]
    /\ finished = FALSE
    /\ pendingClaim = {}

(***************************************************************************)
(* BUGGY CLAIM STEP 1: Lee que el job está queued (no atómico)            *)
(***************************************************************************)
ClaimRead(w) ==
    /\ workerAlive[w]
    /\ jobState = "queued"
    /\ w \notin pendingClaim
    /\ pendingClaim' = pendingClaim \union {w}
    /\ UNCHANGED <<jobState, jobOwner, leaseValid, attempts, workerAlive, workerStalled, finished>>

(***************************************************************************)
(* BUGGY CLAIM STEP 2: Escribe el update (sin verificar de nuevo)          *)
(***************************************************************************)
ClaimWrite(w) ==
    /\ workerAlive[w]
    /\ w \in pendingClaim
    /\ jobState' = "running"
    /\ jobOwner' = w
    /\ leaseValid' = TRUE
    /\ attempts' = attempts + 1
    /\ pendingClaim' = pendingClaim \ {w}
    /\ workerStalled' = [workerStalled EXCEPT ![w] = FALSE]
    /\ UNCHANGED <<workerAlive, finished>>

Renew(w) ==
    /\ workerAlive[w]
    /\ ~workerStalled[w]
    /\ jobState = "running"
    /\ jobOwner = w
    /\ leaseValid' = TRUE
    /\ UNCHANGED <<jobState, jobOwner, attempts, workerAlive, workerStalled, finished, pendingClaim>>

FinishDone(w) ==
    /\ workerAlive[w]
    /\ jobState = "running"
    /\ jobOwner = w
    /\ leaseValid
    /\ attempts <= MaxAttempts
    /\ jobState' = "done"
    /\ finished' = TRUE
    /\ UNCHANGED <<jobOwner, leaseValid, attempts, workerAlive, workerStalled, pendingClaim>>

FinishFailed(w) ==
    /\ workerAlive[w]
    /\ jobState = "running"
    /\ jobOwner = w
    /\ leaseValid
    /\ jobState' = "failed"
    /\ finished' = TRUE
    /\ UNCHANGED <<jobOwner, leaseValid, attempts, workerAlive, workerStalled, pendingClaim>>

Stall(w) ==
    /\ workerAlive[w]
    /\ ~workerStalled[w]
    /\ jobOwner = w
    /\ workerStalled' = [workerStalled EXCEPT ![w] = TRUE]
    /\ UNCHANGED <<jobState, jobOwner, leaseValid, attempts, workerAlive, finished, pendingClaim>>

LeaseExpires(w) ==
    /\ workerStalled[w]
    /\ jobOwner = w
    /\ leaseValid
    /\ leaseValid' = FALSE
    /\ UNCHANGED <<jobState, jobOwner, attempts, workerAlive, workerStalled, finished, pendingClaim>>

Crash(w) ==
    /\ workerAlive[w]
    /\ workerAlive' = [workerAlive EXCEPT ![w] = FALSE]
    /\ leaseValid' = IF jobOwner = w THEN FALSE ELSE leaseValid
    /\ pendingClaim' = pendingClaim \ {w}
    /\ UNCHANGED <<jobState, jobOwner, attempts, workerStalled, finished>>

Recovery(w) ==
    /\ ~workerAlive[w]
    /\ workerAlive' = [workerAlive EXCEPT ![w] = TRUE]
    /\ workerStalled' = [workerStalled EXCEPT ![w] = FALSE]
    /\ UNCHANGED <<jobState, jobOwner, leaseValid, attempts, finished, pendingClaim>>

Next ==
    \/ \E w \in Workers:
        \/ ClaimRead(w)
        \/ ClaimWrite(w)
        \/ Renew(w)
        \/ FinishDone(w)
        \/ FinishFailed(w)
        \/ Stall(w)
        \/ LeaseExpires(w)
        \/ Crash(w)
        \/ Recovery(w)

Spec == Init /\ [][Next]_vars

(* INVARIANTE que debe VIOLARSE: dos workers creen que tienen el job *)
NoDoubleClaim ==
    Cardinality(pendingClaim) <= 1

(* Dos owners no pueden estar "ejecutando" el job simultáneamente *)
AtMostOneExecutor ==
    jobState = "running" =>
        Cardinality({w \in Workers: jobOwner = w \/ w \in pendingClaim}) <= 1

=============================================================================
