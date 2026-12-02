--------------------- MODULE JobLease_Buggy_NoOwnerCheck ---------------------
(***************************************************************************)
(* BUGGY: Finish sin chequear owner.                                        *)
(* Un zombie (worker que perdió el lease) puede escribir después del        *)
(* takeover.                                                                *)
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
    lastWriter  \* Quién escribió el resultado (para detectar zombie writes)

vars == <<jobState, jobOwner, leaseValid, attempts, workerAlive, workerStalled, finished, lastWriter>>

NULL == "NULL"

TypeOK ==
    /\ jobState \in {"queued", "running", "done", "failed"}
    /\ jobOwner \in Workers \union {NULL}
    /\ leaseValid \in BOOLEAN
    /\ attempts \in 0..MaxAttempts+1
    /\ workerAlive \in [Workers -> BOOLEAN]
    /\ workerStalled \in [Workers -> BOOLEAN]
    /\ finished \in BOOLEAN
    /\ lastWriter \in Workers \union {NULL}

Init ==
    /\ jobState = "queued"
    /\ jobOwner = NULL
    /\ leaseValid = FALSE
    /\ attempts = 0
    /\ workerAlive = [w \in Workers |-> TRUE]
    /\ workerStalled = [w \in Workers |-> FALSE]
    /\ finished = FALSE
    /\ lastWriter = NULL

Claim(w) ==
    /\ workerAlive[w]
    /\ \/ (jobState = "queued")
       \/ (jobState = "running" /\ ~leaseValid)
    /\ jobState' = "running"
    /\ jobOwner' = w
    /\ leaseValid' = TRUE
    /\ attempts' = attempts + 1
    /\ workerStalled' = [workerStalled EXCEPT ![w] = FALSE]
    /\ UNCHANGED <<workerAlive, finished, lastWriter>>

Renew(w) ==
    /\ workerAlive[w]
    /\ ~workerStalled[w]
    /\ jobState = "running"
    /\ jobOwner = w
    /\ leaseValid' = TRUE
    /\ UNCHANGED <<jobState, jobOwner, attempts, workerAlive, workerStalled, finished, lastWriter>>

(***************************************************************************)
(* BUGGY FINISH: No chequea si es el owner actual.                         *)
(* Cualquier worker que alguna vez tuvo el lease puede escribir.           *)
(***************************************************************************)
FinishDone_Buggy(w) ==
    /\ workerAlive[w]
    /\ jobState = "running"
    \* BUGGY: no chequea jobOwner = w ni leaseValid
    /\ attempts <= MaxAttempts
    /\ jobState' = "done"
    /\ finished' = TRUE
    /\ lastWriter' = w
    /\ UNCHANGED <<jobOwner, leaseValid, attempts, workerAlive, workerStalled>>

FinishFailed_Buggy(w) ==
    /\ workerAlive[w]
    /\ jobState = "running"
    \* BUGGY: no chequea jobOwner = w ni leaseValid
    /\ jobState' = "failed"
    /\ finished' = TRUE
    /\ lastWriter' = w
    /\ UNCHANGED <<jobOwner, leaseValid, attempts, workerAlive, workerStalled>>

Stall(w) ==
    /\ workerAlive[w]
    /\ ~workerStalled[w]
    /\ jobOwner = w
    /\ workerStalled' = [workerStalled EXCEPT ![w] = TRUE]
    /\ UNCHANGED <<jobState, jobOwner, leaseValid, attempts, workerAlive, finished, lastWriter>>

LeaseExpires(w) ==
    /\ workerStalled[w]
    /\ jobOwner = w
    /\ leaseValid
    /\ leaseValid' = FALSE
    /\ UNCHANGED <<jobState, jobOwner, attempts, workerAlive, workerStalled, finished, lastWriter>>

Crash(w) ==
    /\ workerAlive[w]
    /\ workerAlive' = [workerAlive EXCEPT ![w] = FALSE]
    /\ leaseValid' = IF jobOwner = w THEN FALSE ELSE leaseValid
    /\ UNCHANGED <<jobState, jobOwner, attempts, workerStalled, finished, lastWriter>>

Recovery(w) ==
    /\ ~workerAlive[w]
    /\ workerAlive' = [workerAlive EXCEPT ![w] = TRUE]
    /\ workerStalled' = [workerStalled EXCEPT ![w] = FALSE]
    /\ UNCHANGED <<jobState, jobOwner, leaseValid, attempts, finished, lastWriter>>

Next ==
    \E w \in Workers:
        \/ Claim(w)
        \/ Renew(w)
        \/ FinishDone_Buggy(w)
        \/ FinishFailed_Buggy(w)
        \/ Stall(w)
        \/ LeaseExpires(w)
        \/ Crash(w)
        \/ Recovery(w)

Spec == Init /\ [][Next]_vars

(* INVARIANTE que debe VIOLARSE: solo el holder actual escribe *)
OnlyHolderWrites ==
    finished => (lastWriter = jobOwner)

=============================================================================
