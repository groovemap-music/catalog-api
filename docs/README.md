# Catalog API documentation

Guides for operators and developers of the GrooveMap `catalog-api` service. New to the
service? Start with [Configuration](configuration.md) and the
[API service guide](../api/README.md).

These guides cover only the `catalog-api` repository boundary. Deployment topology,
infrastructure credentials, and cross-service orchestration are owned by their respective
GrooveMap repositories.

```mermaid
flowchart TD
    Overview[README] --> Configure[Configuration]
    Overview --> Operate[Administration]
    Overview --> Develop[Usage and performance]
    Overview --> Evaluate[Offline evaluation]
    Overview --> Decide[Architecture decisions]
    Overview --> Release[Release compliance]
```

- [Configuration](configuration.md)
- [Administration](admin-guide.md)
- [Native identity and first-party activity](identity-and-activity.md)
- [Authority-separated evidence readers](evidence-readers.md)
- [Prototype baselines and serving proposal](prototypes/README.md)
- [CrateFit item-in-hand fit profile](cratefit.md)
- [Catalogue identifiers, credits, and country](catalog-identifiers.md)
- [Records Discogs removed](removed-records.md)
- [Usage examples](usage-examples.md)
- [Logging](logging-guide.md)
- [Log emoji conventions](emoji-guide.md)
- [Database resilience](database-resilience.md)
- [Valkey write rejection, verified against real servers](valkey-noeviction-verification.md)
- [Performance](performance-guide.md)
- [Coverage policy](coverage-policy.md)
- [Cypher performance audit, 2026-11-04](cypher-performance-audit-2026-11-04.md)
- [Query performance optimizations](query-performance-optimizations.md)
- [SQL performance audit, 2026-11-04](sql-performance-audit-2026-11-04.md)
- [Offline evaluation harness](evaluation.md)
- [Precomputed similar artists](similar-artists-precomputed.md)
- [Transactional email decision](transactional-email-provider-decision.md)
- [Architecture decisions](architecture-decisions.md)
- [SQL/PGQ backend removal and recovery](pgq-removal.md)
- [Release compliance](release-compliance.md)
- [Test assertion audit](test-assertion-audit.md)
- [History rewrite approval gate](history-rewrite-gate.md)
