# Security

Please report problems privately: open this repository's **Security** tab and choose **Report a vulnerability**. Do not open a public issue for a security problem.

## What the hub assumes

- It listens on 127.0.0.1 only, accepts only loopback `Host` names, refuses proxied requests, requires a custom header on every POST, and forbids other pages to frame the card.
- Programs running on the same machine are trusted. Any of them can create, read and answer asks. This is by design and is not a vulnerability on its own.

Worth reporting: a web page or a wing that can read or answer asks, agent-supplied text that runs as script in the card, or anything that makes the popup launch a program.
