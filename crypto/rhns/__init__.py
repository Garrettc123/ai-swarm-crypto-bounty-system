"""RHNS modules used by crypto/opportunity_engine.py.

The engine is the procedural core: it runs one cognitive cycle per scan and calls these
modules, which keep no global state and never touch the network:

* graph        declarative memory: a knowledge graph of owners, repositories, listings and rails
* episodes     episodic memory of the engine's own runs, and drift between them
* procedural   production-rule and evidence-step statistics
* learner      the learned (sub-symbolic) layer: an online logistic model over hashed features
* feedback     outcomes reported by a person (paid, real, not_real, scam)
* search       recursive best-first evidence search over the listings worth a closer look
* deliberation explicit checks for each listing a person is asked to look at
* motor        work packets written for a person; the only files the engine writes besides its reports
"""
