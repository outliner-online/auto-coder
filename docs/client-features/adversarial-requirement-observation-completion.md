# Bounded requirement-observation completion

Ordinary adversarial PR validation may produce observation-sized evidence for only part of an Issue requirement. After the existing dynamic-check and known test-oracle-gap paths finish, the controller selects up to eight unfinished, distinguishable observations for one focused verification pass. The request names the qualified requirement, exact remaining question, canonical boundary, current target, and available evidence.

Terminal observations and equivalent attempts against the same evidence and method are not scheduled again. Because selection is a bounded batch rather than a restart at the first open requirement, a repeatedly unresolved item does not displace later eligible observations. One check may support multiple selected observations, but each conclusion is admitted only against its own selected boundary.

The focused response is accepted only while the repository, PR head, base, validation snapshot, Requirement manifest, and review workspace remain current. Unselected or boundary-changing results, recursive execution requests, findings, gaps, and thread effects are rejected. Duplicate evidence is merged idempotently, conflicting current evidence remains visible for adjudication, and the native whole-PR verdict and correction eligibility remain owned by the ordinary coordinator.

If focused verification fails or cannot finish, the original partial evidence is retained and the observation records the verifier-side limiting condition. A timeout, refusal, unavailable capability, or exhausted verification opportunity does not establish a product violation or authorize an implementation correction.
