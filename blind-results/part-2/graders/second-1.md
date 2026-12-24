# second-1 grading notes

## kururugi-esc (6-layer, 38 x 24 mm ESC)
Step 1 (before reading findings):
1. The bridge's bulk ceramics C1-C5 (5 x 2.2u 1206) are at the far edge (VBAT pads x=84.1, y=30.8-41.1) and their VBAT side hangs on 1.0 mm F.Cu tracks from the J1 via field (all VBAT vias with x>80 lie at y<28.4); C5 is 13 mm down that strip. No VBAT-GND ceramic sits at any half bridge; Q5 drain to the J1 via field is about 25 mm. Mitigated by the VBAT In2 / GND In3 plane pair 0.1 mm apart. Worth fixing, not must-fix.
2. LM5160 input caps C10/C11 are 4-5 mm from VIN/PGND and connect by one 0.2 mm via, the In2 plane and two vias. Worth fixing.

Findings:
- Item 1 hot_loop: FALSE (conf 0.55). Switch/shunt/return are right, the closing capacitor is not: C10 is a buck input cap behind one via; C1-C5 are the bridge's. Lengths quoted describe the wrong loop. It is a question, so the user can correct it (fix: helps).
- Item 2 via_current: FALSE (conf 0.75). Geometry true, premise false (same C10 mix-up). Suggested "bring C10 and Q1 onto one layer" is meaningless: both are on F.Cu.

Coverage: problem 1 not covered (item 1 looks at the bridge loop but with the wrong capacitor, so it never reaches C1-C5 or their 1 mm feed). Problem 2 is touched by item 2 only by accident (right via, wrong reason).

## f1tenth-powerboard (2-layer)
Step 1: none found. TPS51386 input loop is on F.Cu (C3 100n 3.3 mm from VIN/PGND), B.Cu ground is unbroken.
- Item 1 connector: FALSE (conf 0.85). D+ and D- are one net, two pads, a 2 mm track: a charge-only short. Nothing to protect. Fix: no effect.
Coverage: nothing to cover.

## pen-oscilloscope (4-layer, 0.8 mm)
Step 1: nothing must-fix. USB HS pair loses its In1 reference for 1.3 mm (D+) and 2.3 mm (D-) of 17 mm where the VBUS route is cut into In1 near the wire pads (156.3,111); In2 is solid below. Buck is tight.
- Item 1 edge_decap: FALSE (conf 0.95). U2 is an opto relay, INOUT2 is a contact on the scope input, /DCC_IN_40V is a signal node. Fix (100 nF to ground on the probe input) is harmful.
Coverage: USB reference gap not covered.

## Recurring faults
- Role guessing: nearest capacitor on a rail is taken as the stage's capacitor (ESC, twice); a relay contact is taken as a supply pin (pen); a two-pad shorted net is taken as a data line (f1tenth).
- Derived findings inherit the wrong premise (item 2 of the ESC depends on item 1's unconfirmed path, yet is shown unhidden).
- Sentinel numbers shown as measurements ("99.0 mm", "0.0 mm away").

## What was good
- Geometry itself was accurate wherever I checked: via position and size, track width, pad coordinates, plane distances.
- The ESC hot loop is posed as a question, and the via finding says plainly that the tool does not know the current.
