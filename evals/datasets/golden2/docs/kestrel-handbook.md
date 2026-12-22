# Kestrel Queue Operations Handbook

Kestrel Queue is the internal message queue used by the Harbourline logistics platform. It moves shipment events, invoice jobs and driver notifications between services. This handbook describes how Kestrel is deployed, how messages are stored and retried, and what to do when something goes wrong. It applies to Kestrel version 4.2 and later.

## 1. Architecture

A Kestrel cluster has three kinds of nodes. Broker nodes accept messages from producers and hand them to consumers. Ledger nodes store every message on disk in append-only segment files. A single coordinator node assigns topics to brokers and watches node health. Production clusters run five broker nodes, three ledger nodes and one coordinator, with a standby coordinator that takes over within 20 seconds if the primary stops sending heartbeats.

Producers publish to a topic. Each topic is split into partitions, and each partition belongs to exactly one broker at a time. The default is 12 partitions per topic; high-volume topics such as shipment-events use 48. A message key decides the partition, so all messages with the same key arrive in order. Messages without a key are spread across partitions in round-robin order and have no ordering guarantee.

Consumers join a consumer group. Within a group, each partition is read by one consumer, so adding consumers beyond the number of partitions does not increase throughput. Kestrel tracks each group's position in each partition as an offset, which consumers commit after they finish processing a message.

## 2. Message storage and retention

Ledger nodes write messages into segment files of 256 MB. When a segment is full it is closed, compressed with zstd and never modified again. Each message is replicated to two ledger nodes before the broker acknowledges it to the producer, so a single ledger failure never loses acknowledged messages.

Retention depends on the message class. Standard messages are kept for 7 days after they are written. Billing messages, which carry invoice and payment events, are kept for 400 days to satisfy the finance audit policy. Telemetry messages from driver apps are kept for only 36 hours because they are high volume and low value after the trip ends. Retention is measured from the time the message was written, not from the time it was consumed.

Snapshots are different from retention. Every night at 02:00 UTC the ledger nodes take a snapshot of all closed segments and copy it to cold storage. Snapshots are kept for 35 days by default, and the platform team can extend this to 90 days for a specific topic when a legal hold is requested. Restoring a topic from a snapshot takes roughly one hour per 500 GB of data.

The maximum message size is 1 MB. Producers that need to send larger payloads, such as scanned delivery receipts, must upload the payload to object storage and publish a message that contains only the object's address. Messages over the limit are rejected with the error code KQ-413.

## 3. Delivery and retries

Kestrel delivers each message at least once. A consumer that crashes after processing a message but before committing its offset will receive that message again, so every consumer must be idempotent. The recommended pattern is to store the message ID together with the result of processing it and to skip messages whose ID has already been stored.

When a consumer reports a failure, Kestrel retries the message with exponential backoff. The first retry happens after 2 seconds, and each following retry waits twice as long as the previous one, up to a maximum wait of 10 minutes between attempts. After 8 failed attempts the message is moved to the topic's dead-letter queue, named after the topic with the suffix .dlq, for example invoice-jobs.dlq.

Messages in a dead-letter queue are kept for 14 days. The on-call engineer reviews the dead-letter dashboard every morning. Messages can be replayed from the dead-letter queue to the original topic with the command kestrel dlq replay, which accepts a time range and an optional filter on the message key. Replaying does not reset the attempt counter, so a message that fails again goes straight back to the dead-letter queue.

Consumers have a visibility timeout of 30 seconds. If a consumer takes a message and neither acknowledges it nor reports a failure within that time, Kestrel assumes the consumer is stuck and makes the message available to another consumer in the same group. Long-running jobs, such as generating a monthly invoice PDF, should extend the timeout with a heartbeat every 10 seconds instead of raising the timeout for the whole topic.

## 4. Throughput and limits

Each broker node handles up to 40,000 messages per second for messages under 4 KB. Above that rate the broker starts returning the error code KQ-429 and producers must back off. The client libraries do this automatically with a jittered delay between 100 and 500 milliseconds.

Each producer may publish at most 5,000 messages per second per topic by default. Teams that need more must file a capacity request with the platform team at least two weeks before the launch; the platform team then raises the quota and, if needed, adds partitions. Consumer groups have no rate limit, but a group that falls more than 1 million messages behind triggers a lag alert.

The cluster is sized to keep disk usage on ledger nodes below 70 percent. When usage passes 80 percent, the coordinator stops assigning new topics to the affected ledger nodes. At 90 percent, producers on standard topics receive KQ-507 errors while billing topics continue to be accepted, so that invoices are never dropped.

## 5. Security

All connections to Kestrel use TLS 1.3. Producers and consumers authenticate with short-lived certificates issued by the internal certificate authority, valid for 24 hours and rotated automatically by the sidecar agent. Access to topics is granted per service in the access file, which lists, for each topic, the services that may publish and the services that may consume.

Billing topics are encrypted a second time at the message level with keys held in the key management service. Only the invoicing and payments services can decrypt them. Engineers cannot read the content of billing messages, even during an incident; they can see message IDs, sizes and timestamps.

Administrative commands, such as deleting a topic or replaying a dead-letter queue, require an approval from a second engineer in the change tool. Every administrative command is written to the audit log, which is kept for 2 years.

## 6. Monitoring and alerts

The main dashboard shows, for every topic, the publish rate, the consume rate, consumer lag and the size of the dead-letter queue. Alerts go to the on-call rotation through the paging system.

The following alerts page the on-call engineer immediately: a broker node down for more than 2 minutes, coordinator failover, ledger disk usage above 80 percent, and consumer lag above 1 million messages. Dead-letter queue growth of more than 1,000 messages in an hour creates a ticket but does not page.

Kestrel exports metrics every 15 seconds. Metrics are kept at full resolution for 30 days and as hourly averages for 13 months.

## 7. Incident runbooks

### 7.1 A broker node is down

Check whether the coordinator has already moved the node's partitions to other brokers; this normally happens within 45 seconds. If partitions are still unassigned after 5 minutes, run kestrel coordinator rebalance. Do not restart the coordinator during a broker outage, because a coordinator restart pauses all partition assignment for about 90 seconds.

### 7.2 Consumer lag is growing

First check whether the consumers are failing (the dead-letter queue grows) or only slow (no failures, but the consume rate is below the publish rate). For slow consumers, add consumers up to the number of partitions. If the group already has one consumer per partition, ask the platform team to add partitions; partitions can be added but never removed, and adding them changes which partition a key maps to for new messages.

### 7.3 Ledger disk is filling up

Find the topics that grew most in the last 24 hours on the storage dashboard. Telemetry topics are the usual cause. As a temporary measure, the platform team can shorten telemetry retention from 36 hours to 12 hours. Never shorten retention on billing topics: the 400-day retention is a legal requirement.

## 8. Ownership and support

Kestrel is owned by the Platform Infrastructure team. The team runs office hours on Tuesdays and Thursdays from 15:00 to 16:00. Urgent problems outside office hours go to the platform on-call rotation through the paging system; non-urgent questions go to the #kestrel-help channel. Planned maintenance happens on the first Sunday of each month between 03:00 and 05:00 UTC, during which producers may see brief KQ-503 errors and must retry.

Version 4.3, planned for next quarter, adds tiered storage, which moves closed segments older than 3 days to object storage automatically, and exactly-once delivery for consumers that use transactions.
