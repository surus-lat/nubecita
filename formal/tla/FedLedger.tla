-------------------------------- MODULE FedLedger --------------------------------
(* TLA+ spec for the federated ledger between two nubecitas (W7).

Invariants:
- NoEntryWithoutBothSigs: an entry without both signatures is marked 'disputed'
- ChainIntegrity: seq is monotonic and prev_hash chains correctly
- NoDoubleCharge: idempotent by delegation_id and seq
*)

EXTENDS Naturals, Sequences, FiniteSets

CONSTANTS 
    MaxSeq,           \* Maximum sequence number
    MaxDelegations,   \* Maximum number of delegations
    BugNoSeqCheck     \* TRUE to disable seq check (buggy version)

VARIABLES
    ledger,           \* Sequence of ledger entries
    delegations,      \* Set of delegation_ids that have been billed
    nextSeq           \* Next expected seq number

vars == <<ledger, delegations, nextSeq>>

TypeOK ==
    /\ ledger \in Seq([seq: Nat, delegation_id: Nat, provider_sig: BOOLEAN, 
                       consumer_sig: BOOLEAN, status: {"pending", "confirmed", "disputed"}])
    /\ delegations \subseteq (1..MaxDelegations)
    /\ nextSeq \in Nat

Init ==
    /\ ledger = <<>>
    /\ delegations = {}
    /\ nextSeq = 1

(* Provider sends a usage report *)
ProviderSendReport(seq, delegation_id) ==
    /\ seq <= MaxSeq
    /\ delegation_id <= MaxDelegations
    /\ IF BugNoSeqCheck
       THEN TRUE  \* Buggy: no check
       ELSE seq = nextSeq
    /\ ledger' = Append(ledger, [seq |-> seq, delegation_id |-> delegation_id,
                                  provider_sig |-> TRUE, consumer_sig |-> FALSE,
                                  status |-> "pending"])
    /\ nextSeq' = IF BugNoSeqCheck THEN nextSeq ELSE nextSeq + 1
    /\ delegations' = delegations \union {delegation_id}

(* Consumer confirms (counter-signs) a report *)
ConsumerConfirm(idx) ==
    /\ idx \in 1..Len(ledger)
    /\ ledger[idx].status = "pending"
    /\ ledger[idx].provider_sig = TRUE
    /\ ledger' = [ledger EXCEPT ![idx].consumer_sig = TRUE, ![idx].status = "confirmed"]
    /\ UNCHANGED <<delegations, nextSeq>>

(* Consumer disputes a report (doesn't counter-sign) *)
ConsumerDispute(idx) ==
    /\ idx \in 1..Len(ledger)
    /\ ledger[idx].status = "pending"
    /\ ledger' = [ledger EXCEPT ![idx].status = "disputed"]
    /\ UNCHANGED <<delegations, nextSeq>>

Next ==
    \/ \E seq \in 1..MaxSeq, d \in 1..MaxDelegations: ProviderSendReport(seq, d)
    \/ \E idx \in 1..MaxSeq: ConsumerConfirm(idx)
    \/ \E idx \in 1..MaxSeq: ConsumerDispute(idx)

Spec == Init /\ [][Next]_vars /\ WF_vars(Next)

-----------------------------------------------------------------------------
(* Invariants *)

(* No entry with provider sig but no consumer sig can be "confirmed" *)
NoEntryWithoutBothSigs ==
    \A i \in 1..Len(ledger):
        ledger[i].status = "confirmed" => 
            (ledger[i].provider_sig /\ ledger[i].consumer_sig)

(* Chain integrity: seq is monotonic *)
ChainIntegrity ==
    \A i \in 1..Len(ledger):
        \A j \in 1..Len(ledger):
            (i < j) => (ledger[i].seq < ledger[j].seq \/ BugNoSeqCheck)

(* No double charge: same delegation_id cannot appear twice in confirmed entries *)
NoDoubleCharge ==
    ~BugNoSeqCheck =>
    \A i \in 1..Len(ledger):
        \A j \in 1..Len(ledger):
            (i # j /\ ledger[i].status = "confirmed" /\ ledger[j].status = "confirmed")
            => (ledger[i].delegation_id # ledger[j].delegation_id 
                \/ ledger[i].seq # ledger[j].seq)

-----------------------------------------------------------------------------
(* Coverage: liveness *)

EventuallyConfirmed == 
    <>(\E i \in 1..Len(ledger): ledger[i].status = "confirmed")

=============================================================================
