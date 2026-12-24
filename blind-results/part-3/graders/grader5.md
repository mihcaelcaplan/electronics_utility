# grader5: independent check of layout findings (4 boards, 13 entries)

Method: parser only (`emc_advisor.board.load_board`) plus KiCad 9 PDF plots of copper layers; scripts are in this folder (ov2.py, gap.py, iso2.py, local.py, near.py, net.py, pads.py, g_*.py). Step 1 was done per board before its findings were read, with one exception: the first two echook entries scrolled past when I first printed the pack, before I had looked at that board. No schematics were opened and no project page was fetched.

## defocuser-lite (2 layers, MT3608 boost + TMC2209, built)
Step 1
- Must-fix: the boost hot loop is board-sized. D1 (143.8,118.6) is 21 mm from U2 (159.5,103.6); the switch node is 36.3 mm of 0.5 mm track; D1.K to the 22 uF C2 is a further 29 mm of 0.5 mm track. Loop perimeter about 65-70 mm.
- Worth fixing: all boost power paths are 0.5 mm tracks.
Covered: the first by items 4 (loop, as a question) and 1 (switch node). The track width is not covered.
Grades: 1 TRUE-ACT, 4 TRUE-ACT, 2 TRUE-MINOR, 3 TRUE-MINOR.

## echook-bms-comms (4 layers, Teensy 4.1, isolated CAN, smart switches, untested)
Step 1
- Worth fixing: there is no ground plane inside the board (F signals + GND pour / In1 +5V,+12V / In2 +3.3V / B GND pour, 1.24 mm core). 449 mm of signal track is routed in In1 and opens a 5.8 mm x ~55 mm void (x 163-227, y 96.6-102.4) under the Teensy-to-driver bus; logic lines lie 0.1 mm above the analog MULTISENSE tracks.
- Isolation barrier checked and clean: 3.0-3.1 mm between isolated and primary copper on every layer pair, no overlap.
Covered: the void is what items 1, 2 and 5 measure, but they present it as a fast-signal return problem on nets that are static or slow; the stackup and the logic-over-analog coupling are not stated.
Grades: 3 TRUE-ACT (D46 ground tongue), 1/2/5 TRUE-MINOR, 4 FALSE.

## switchbot-pdm (4 layers, ESP32-S3, two bucks, likely built)
Step 1
- Worth fixing: U3 TLV62569 has one input capacitor, C12, reached over 11.0 mm of track (6.7 mm straight); no other capacitor on V_5V_OR.
- Otherwise sound: solid In1 GND, LMR36520 input capacitor C5 2.5 mm from VIN, antenna area x>92.6, y 24-72 free of copper on F, In1 and B.
Covered: no. The decoupling check looked at U2.6, U15 and U1.39 and not at U3 VIN.
Grades: 1 TRUE-ACT, 2 TRUE-MINOR, 3 FALSE.

## ethernet4pizero-poe (4 layers, ENC28J60 + TPS2375 PoE, likely built)
Step 1
- Must-fix: POE_V+ and POE_V- are routed inside the In1 GND plane and cut a 3.7 mm wide slot across SCK, SI and SO; the conductors in the slot go out on the Ethernet cable.
- Worth fixing (architectural): the PoE front end is not isolated; RTN = GND = RJ45 shield = Pi ground.
Covered: the slot by item 1 (SCK only). The isolation question is not covered and is outside a geometry check.
Grade: 1 TRUE-ACT.

## Recurring faults in the findings
- Role inference from MCU pad names. Teensy pads carry every alternate function in their name ('20_A6_TX5_LRCLK1', '26_A12_MOSI1'), so a switch on/off line became a 'clock' and a sense-enable line 'fast digital'. Where the tool asked first (echook 2, 5) no harm is done; echook 1 was shown as fact with a fix.
- Supply recognition by net name. VBATT_SENSE (a divider tap into an ADC pin) was treated as a rail and given an 80.6 mm decoupling error (switchbot 3). U2.6 was treated as a supply input when it is an LDO output, so the fix says 'add 100 nF' where 'move the 1 uF' is meant.
- The ground-via rule assumes ground is on another layer. On echook the outer pours are the only ground; under D48 all three other layers are +12V, so the finding has no fix and no meaning there, while D46 is a real problem for a different reason (a pour tongue under 0.6 mm wide).
- Fix texts that the tool's own explanation defeats: 'add another via' where the 0.3 mm track is the limit (defocuser 3); 'a capacitor gains less than a fifth' (defocuser 2); 'fill the void' where the void is eight routed tracks (echook 1).
- A wrong side remark in a hidden fix: the In1 routing void on echook is called part of an isolation gap (echook 2).
- Consequences understated where they matter most: the ethernet finding does not say that the slot holds the PoE lines, or that SI and SO cross it too.

## What was good
- Measured numbers matched mine wherever I recomputed them: 3.71 mm (ethernet), 14.15 vs 14.2 mm (echook 5), 5.1 mm and 11.0 mm (switchbot), 3.6 mm and the via coordinates (defocuser), 6.6 mm (D46).
- The two most important real problems in the pack (defocuser boost loop, ethernet plane slot) were both found, and the boost loop path was traced correctly through the right capacitor.
- Uncertain roles were mostly put to the user as a question, with the fix held back; assumptions and thresholds are stated as the tool's own choice.
- No finding proposed anything harmful, and none touched the isolation barrier.
