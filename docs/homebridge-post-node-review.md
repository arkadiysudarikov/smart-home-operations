# Homebridge post-update log review — December 15, 2026

Node 24.24.0 started successfully. Initial UI accessory fetch failures occurred while child bridges were starting; none recurred after startup in the inspected log window.

The local action plugin now publishes valid HomeKit Name values for new and cached accessories. Emoji labels remain in ConfiguredName and action metadata. UUID inputs, serial numbers, webhook paths, and handlers remain unchanged. No security or appliance actions are invoked during validation.

Validation: five action-plugin unit tests, followed by deployed read-only HAP verification and log review. A rollback copy of the deployed plugin is retained.

Remaining limitations: the Office Somfy gateway did not answer discovery while the other six did, and its fallback hostname failed to resolve. A listening child-bridge port does not establish shade-gateway health. Calendar Scheduler 2.3.0 is the latest registry release and declares Node 20/22 support; its vendor compatibility warning remains unresolved. Other plugins also publish emoji Name values and require separate identity-preserving fixes.

Principle tradeoff: Kleppmann's emphasis on consistent representations is traded against retaining existing friendly emoji labels: HomeKit Name and ConfiguredName now differ deliberately. A single normalization function, stable identifiers, and tests for unchanged action paths mitigate ambiguity. Continuous Delivery's repeatable-deployment principle is limited by a locally installed custom plugin; the source change is PR-backed and the deployed file is checked against that source, with a rollback copy.
