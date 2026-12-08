# Miso 359 wire fixtures

Public synthetic fixtures copied from the supplied `/home/dev03/aifabrix-miso-359` working tree,
`packages/miso-controller/tests/fixtures/managed-identity/`, on 2026-12-07.
These are contract examples, not issued credentials or release evidence.

- `sdk-oauth-contract.json`: SHA-256 `a2e2452f559253d70aa058a23b94b580f46dd7c9685fe913de9e2b7eb60f4dcc`.
- `receiver-policy-contract.json`: SHA-256 `efc221da767a954b3206a8bff82fe0f5dd7e22d92e16d3990306434163dd2f0a`.

The receiver fixture's `response` is the policy payload. Miso's handler sends it with `res.data`,
so SDK HTTP tests wrap it as `{"success": true, "data": response}`. Tests replace fixed timestamps
with current synthetic times. Source HEAD was `c0c3651366e100228db30d5e55ea78e4759e5cd7`; the
fixtures had working-tree changes and are not asserted to be in that commit. Owner qualification
and release remain separate.
