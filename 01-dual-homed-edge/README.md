# Dual-homed edge

AS 65010 buys internet from two providers. ISP1 is primary and ISP2 is backup.

```mermaid
graph TD
  client[client 198.51.100.10] --- inet[inet AS65100]
  inet --- isp1[isp1 AS65001]
  inet --- isp2[isp2 AS65002]
  isp1 ---|eBGP + BFD| edge1
  isp2 ---|eBGP + BFD| edge2
  edge1 ---|iBGP| edge2
  edge1 ---|OSPF| core
  edge2 ---|OSPF| core
  core --- server[server 203.0.113.10]
```

| Link | Subnet |
|------|--------|
| edge1 - core | 10.0.1.0/31 |
| edge2 - core | 10.0.1.2/31 |
| edge1 - edge2 | 10.0.1.4/31 |
| edge1 - isp1 | 100.64.1.0/31 |
| edge2 - isp2 | 100.64.2.0/31 |
| Loopbacks: edge1, edge2, core | 10.0.0.1, .2, .3 /32 |

## Routing

Outbound traffic goes through edge1 because routes from ISP1 get local-preference 200 (ISP2 gets
100). Both edges originate a default into OSPF, with metric 10 on edge1 and 20 on edge2, so the
core fails over if edge1 goes away.

For inbound traffic, edge2 prepends its AS three times toward ISP2. Each edge only advertises
203.0.113.0/24, so we never carry traffic between the providers.

BFD runs on both eBGP sessions to catch a link that stays up but stops forwarding. iBGP runs
between the loopbacks.

The `isp1`, `isp2` and `inet` nodes stand in for the providers.

## Tests

`tests/verify.py` checks the adjacencies, routing policy and reachability, then times three
failures. These are virtual links, so real hardware and providers will converge more slowly.
