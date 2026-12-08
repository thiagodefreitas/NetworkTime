---
description: "What recent research (2019–2026) suggests for ntpstats: estimators, measurement studies, attacks and defences, stability statistics and simulation, ranked by value and effort, with references."
---

# Research agenda: what the literature suggests next

*Surveyed December 2026.* A review of papers and standards from 2019 to 2026 (most from 2023–2026)
on clock synchronisation, Internet and datacenter time measurement, attacks on time, frequency
stability statistics and simulation, read against what ntpstats already does. Each entry was
checked to exist (title, authors, venue; DOI through Crossref or arXiv where given); for most, the
abstract or landing page was read, not the full text. Preprints and entries with weaker
verification are marked **[!]**. Effort: **S** days, **M** weeks, **L** a month or more.

## Already in ntpstats

Several directions the literature points to are covered, and the survey mostly sharpens them:

| Topic | In ntpstats | What the literature adds |
|---|---|---|
| Interleaved mode (RFC 9769), NTP over PTP (RFC 10030), NTS pools, Roughtime (RFC 10049) | clients, capture dissectors, malfeasance reports, the interop dataset | the accuracy gain of interleaving is still unquantified in the dataset (no public server offers it) |
| Floor packet percentage (G.8260) | `network.floor_packet_percentage` | G.8260 Amd. 1 (2024) adds floor-delay determination and exceptional-event handling [30] |
| Gaps in stability data | phase gaps are never bridged: terms that would span one are dropped | a check against the gap cases of Howe and Schlossberger [25]; for *frequency* input, the corrected Allan variance [26] |
| Cornered-hat uncertainty | intervals from propagating each pairwise estimate's variance | KLTS, a Bayesian method that stays valid down to one degree of freedom [28] |
| Levine's algorithms | LOCKCLOCK, its Kalman variant, the poll advisor | [8] as a regression test for the poll advisor |
| Clock-error bounds | `ntpstats bounds` (ClockBound, fbclock), `validate` (chrony's maximum error) | the same coverage test for TrueTime-style bounds [2] and drift-aware bounds [1], against the simulator's ground truth too |

## Proposals, ranked by value over effort

1. **Khronos (RFC 9523) as an analyser and a selection algorithm** [19]. **S–M.** A standardised
   defence against time-shifting attackers: query random subsets of a large pool, trim outliers,
   average, alarm past a threshold. The interop dataset and multi-source logs already hold the
   data; ntpstats would report the offset Khronos would have chosen, when it would have alarmed,
   and what fraction of malicious servers it tolerates, and add it to the estimator bench next to
   RFC 5905 select/cluster. Nothing like it exists in ntpstats.
   *Done (3.10):* `ntpstats.khronos`, the `khronos` and `khronos-guard` estimators, the `pool-attack`
   preset and `dataset --khronos`; see [the bench](research-bench.md#khronos-rfc-9523).
2. **Coverage of advertised uncertainty bounds** [1, 2]. **M.** Generalise `bounds` and
   `validate`: score TrueTime-style ε (sync error + elapsed × maximum drift), ClockBound's
   |offset| + delay/2 + dispersion, and a temperature-aware drift bound (Graham) against the GNSS
   PPS reference and the simulator's ground truth. Few tools can check bounds against truth;
   ntpstats has both kinds of truth.
3. **Path-asymmetry calibration and multi-server asymmetry bounds** [6, 7]. **M.** Asymmetry is
   the dominant error of wide-area NTP and no filter can see it. With the PPS campaign (#41), emit a
   per-server calibration (median one-way difference with an interval) usable as chrony `offset`
   or ntpd `fudge`; without a reference, the multi-server bounds of iHorology [!] narrow it from
   several servers at once.
4. **A pool-robustness view of the open dataset** [9, 10, 12]. **M.** Beverly and Rye (NDSS 2026)
   found only 19.7 % of active pool servers fully independent. Add alias detection (shared refid,
   root dispersion and timestamp fingerprints), operator and AS concentration, and a panel of the
   large providers with their security features (NTS, IPv6, DNSSEC), so the monthly dataset tracks
   exposure as well as accuracy.
5. **Attack injection in the simulator, and detectors** [21, 22]. **M.** Delay attacks (static and
   incremental), and the kernel-level offset and skew primitives of Soomro and Anwar that leave PTP
   traffic unchanged; detectors for PTPsec's cyclic path asymmetry and a PHC / system clock / NTS
   consistency check. Every detector above then gets a reproducible benchmark with ground truth.
6. **Stability statistics for the metrology user** [25–28]. **S–M.** Test the gap handling on the
   Howe–Schlossberger cases and add the Galleani–Sesia correction for gapped frequency data
   (Stable32 frequency files); add the parabolic deviation (PDEV) with EDF intervals, a natural
   statistic for least-squares estimators such as chrony's; add KLTS intervals to the cornered hat.
7. **G.8260 Amd. 1 packet-delay-variation metrics** [30]. **S–M.** Floor-delay determination,
   percentile, band and cluster-range packet selection on NTP and PTP captures, next to the
   existing FPP and time-error code. Telecom users expect them.
8. **Temperature as a covariate** [1]. **M.** Graham bounds drift by about 100 ppb instead of
   200 ppm from on-board temperature sensors. Read hwmon temperatures (or a CSV) into holdover
   prediction and the simulator's oscillator, and report the drift bound with and without them.

Also worth watching: a GNSS-versus-NTS/Roughtime consistency monitor and a timing protection level
from the holdover predictor [16, 17 !], with the public JammerTest 2024 logs as a test fixture;
mesh consensus and path profiling as a bench topology [3, 4] (**L**); congestion-marked sync
packets as an oracle upper bound for minimum-delay filters [5 !] (**S**); anomaly classification
(outlier, phase jump, frequency jump, reset) before stability analysis [18]; Kalman ensemble time
scales as a reference without GNSS [29] (**L**); and the redundancy and failover behaviour of
datacenter PTP profiles [14, 15]; a check of the PTP chain simulator against the worst-case bounds
of IEEE 802.1AS [31, 32] (**S**); paired NTS and plain-NTP results for servers offering both [13];
DNS provenance of pool lookups [20]; evidence-combination and learned detectors as bench baselines
[23 !, 24 !]; and detection of pool members that harvest client addresses [11] (**L**).

**Gaps ntpstats can fill itself.** The survey found no peer-reviewed 2023–2026 study of Roughtime
deployment, no independent evaluation of cloud clock-bound services, and no head-to-head
comparison of chrony, ntpd and ntpd-rs/Statime on the same paths. The interop dataset, `bounds`
and the validation campaign (#41) are each one step from such a study.

## References

1. A. Najafi, M. Wei. Graham: Synchronizing Clocks by Leveraging Local Clock Properties. USENIX NSDI 2022. https://www.usenix.org/conference/nsdi22/presentation/najafi
2. Y. Li et al. Sundial: Fault-tolerant Clock Synchronization for Datacenters. USENIX OSDI 2020. https://www.usenix.org/conference/osdi20/presentation/li-yuliang
3. P. Namyar, Y. Li, W. Wang, N. Dukkipati et al. Firefly: Scalable, Ultra-Accurate Clock Synchronization for Datacenters. ACM SIGCOMM 2025. doi:10.1145/3718958.3750502
4. Y. Lei, J. Li, Z. Liu, R. Joshi, Y. Xia. SyncWise: Error-Aware Time Synchronization for Reconfigurable Data Center Networks. USENIX NSDI 2026. https://www.usenix.org/conference/nsdi26/presentation/lei-syncwise
5. Y. Deshpande, Q. Vogel, L. Becker, K. Aykurt, W. Kellerer. Improving Network Clock Synchronization by Marking Congestion. arXiv:2604.12961, 2026. [!]
6. S. K. Mani, Y. Cao, P. Barford, D. Veitch. iHorology: Lowering the Barrier to Microsecond-level Internet Time. arXiv:2011.06713, 2020. [!]
7. F. Mkacher, A. Duda. Calibrating NTP. IEEE ISPCS 2019. doi:10.1109/ISPCS.2019.8886646
8. J. Levine. The Statistics of Computer Clocks and the Design of Synchronization Algorithms. J. Res. NIST 125:125008, 2020. doi:10.6028/jres.125.008
9. R. Beverly, E. Rye. On Borrowed Time: Measurement-Informed Understanding of the NTP Pool's Robustness to Monopoly Attacks. NDSS 2026. doi:10.14722/ndss.2026.240541
10. G. C. M. Moura, M. Davids, J. Heidemann et al. Deep Dive into NTP Pool's Popularity and Mapping. Proc. ACM Meas. Anal. Comput. Syst. 8(1), 2024. doi:10.1145/3639041
11. E. Rye, R. Beverly. Cleaning the NTP Pool: Detecting and Mitigating NTP-sourced IPv6 Scanning. ACM CCS 2026. doi:10.1145/3830454.3846563
12. SIDN Labs. BigTime: Characterizing Large Time Service Providers. Technical report, 2025–2026. https://www.sidnlabs.nl [!]
13. G. Leclerc, R. Bartos. Experimental Analysis of the Performance and Scalability of Network Time Security for the Network Time Protocol. IEEE ISPCS 2022. doi:10.1109/ISPCS55791.2022.9918378
14. M. Ouellette, T. Kernen. Precision Time Protocol Profile for Datacenter Applications. IEEE ISPCS 2023. doi:10.1109/ISPCS59528.2023.10296942
15. M. Ouellette, O. Obleukhov, A. Byagowi. PTP Client/Server Redundancy and Load Balancing in Datacenter Applications. IEEE ISPCS 2024. doi:10.1109/ISPCS63021.2024.10747720
16. M. Spanghero, P. Papadimitratos. Time-based GNSS attack detection. IEEE Trans. Aerospace and Electronic Systems (early access), 2025. arXiv:2502.03868
17. C. Baweja. A Conditional Timing Protection Level: Holdover-Limited Undetected Time Error Under GNSS Spoofing. arXiv:2606.24210, 2026. [!]
18. F. Mao, X. Gong, S. Gu, Y. Lou. Robust real-time GNSS satellite clock estimation using atomic clock models with anomaly detection and mitigation. Satellite Navigation, 2026. doi:10.1186/s43020-026-00225-9
19. N. Rozen-Schiff, D. Dolev, T. Mizrahi, M. Schapira. A Secure Selection and Filtering Mechanism for the Network Time Protocol with Khronos. RFC 9523, 2024. doi:10.17487/RFC9523
20. P. Jeitner, H. Shulman, M. Waidner. The Impact of DNS Insecurity on Time. IEEE/IFIP DSN 2020. doi:10.1109/DSN48063.2020.00043
21. A. Finkenzeller, O. Butowski, E. Regnath, M. Hamad. PTPsec: Securing the Precision Time Protocol Against Time Delay Attacks Using Cyclic Path Asymmetry Analysis. IEEE INFOCOM 2024. doi:10.1109/INFOCOM52122.2024.10621345
22. M. A. Soomro, F. M. Anwar. Breaking Precision Time: OS Vulnerability Exploits Against IEEE 1588. IEEE ISPCS 2025. arXiv:2510.06421
23. Y. Li et al. Secure Combination of Untrusted Time Information Based on Optimized Dempster–Shafer Theory. arXiv:2406.15501, 2024. [!]
24. O. Cabana, A. M. Youssef, M. Debbabi, E.-N. S. Youssef. Stealthy PTP Delay Attack Mitigation through Machine Learning-Based Detection in Smart Grids. IEEE PES GM 2026. doi:10.1109/PESGM58988.2026.11693415 [!]
25. D. A. Howe, N. Schlossberger. Characterizing Frequency Stability Measurements Having Multiple Data Gaps. IEEE TUFFC 69(2), 2022. doi:10.1109/TUFFC.2021.3137425
26. L. Galleani, I. Sesia. The Corrected Allan Variance: Stability Analysis of Frequency Measurements With Missing Data. IEEE TUFFC, 2019. doi:10.1109/TUFFC.2019.2927424
27. F. Vernotte, M. Lenczner, P.-Y. Bourgeois, E. Rubiola. The Parabolic Variance (PVAR). IEEE TUFFC, 2016. doi:10.1109/TUFFC.2015.2499325; F. Vernotte, S. Chen, E. Rubiola, IEEE TIM, 2021. doi:10.1109/TIM.2021.3073721
28. É. Lantz, C. E. Calosso, E. Rubiola et al. KLTS: A Rigorous Method to Compute the Confidence Intervals for the Three-Cornered Hat and for Groslambert Covariance. IEEE TUFFC, 2019. doi:10.1109/TUFFC.2019.2931911
29. T. Ishizaki, T. Kawaguchi, Y. Yano, Y. Hanado. Explicit ensemble mean clock synchronization for optimal atomic time scale generation. Metrologia, 2026. doi:10.1088/1681-7575/ae549a
30. ITU-T Rec. G.8260 Amd. 1 (01/2024). https://www.itu.int/rec/T-REC-G.8260
31. L. Danielis et al. A Simulation Model for Investigating Clock Synchronization Issues in Time-Sensitive Networks. NetSoft 2022.
32. Q. Bailleul, P. Cuenot, K. Jaffrès-Runser, J.-L. Scharbarg. Worst-case synchronization precision of IEEE 802.1AS. IEEE ETFA 2023.
