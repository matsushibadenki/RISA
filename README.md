<p align="center">
  <img src="docs/images/logo_RISA.png" width="220" alt="RISA logo">
</p>

# RISA

[English](#english) · [日本語](#日本語) · [简体中文](#简体中文) · [Quick start / クイックスタート / 快速开始](#quick-start)

### English

Can an AI learn from past events and apply what it learned to unfamiliar situations without search and storage costs growing with its entire history? RISA (Relationally Involving Self-organizing Architecture) is a Python research prototype that learns a relational world model from structured JSON events. It reuses learned transitions and role relations to predict outcomes and compose plans for new combinations.

RISA includes reproducible benchmarks against simple transition tables. Targeted tests show gains in learning applicability conditions and binding roles. General transfer and sustained cost savings as experience grows remain open questions. See the [roadmap](docs/ROADMAP.md) for the current research priorities and evaluation criteria.

### 日本語

AIは過去の経験を、未知の状況でも使える知識に変え、履歴が増えても検索・保存の負担を抑えられるでしょうか。RISA（Relationally Involving Self-organizing Architecture）は、構造化されたJSONイベントから関係的な世界モデルを学ぶPythonの研究プロトタイプです。学習した状態遷移や役割の関係を再利用し、新しい組み合わせで結果を予測し、計画を組み立てます。

再現可能なベンチマークで、単純な遷移表と比較できます。一部の課題では適用条件の学習と役割の束縛が改善しました。未知の状況への汎用的な転移や、経験が増えても費用を抑えられるかは研究中です。現在の優先事項と評価基準は[ロードマップ](docs/ROADMAP.md)をご覧ください。

### 简体中文

AI能否从过去的事件中学习可复用的知识，将其应用于陌生情境，同时控制随历史增长的搜索和存储成本？RISA（Relationally Involving Self-organizing Architecture）是一个Python研究原型，从结构化JSON事件中学习关系世界模型，并利用所学的状态转移和角色关系，在新组合中预测结果和制定计划。

项目提供可复现的基准测试，可与简单的状态转移表比较。部分实验显示，适用条件学习和角色绑定有所改善。能否广泛迁移到陌生情境，以及能否控制经验增长带来的成本，仍是研究问题。当前重点和评估标准见[路线图](docs/ROADMAP.md)。

## Current evidence

<details>
<summary>G1–G3.2 experiments / G1〜G3.2の実験 / G1–G3.2 实验</summary>

| Stage          | What was measured                                                                      | Result and limit                                                                                                                                                                                                                                                                                                                                                                                              |
| -------------- | -------------------------------------------------------------------------------------- | ------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| G1             | Synthetic control, composition, binding, uncertainty and A→B→A drift tasks             | Structural primitives support multi-step planning, but RISA tied the strongest applicable grounded-transition baseline on the main static tasks. The original B drift phase reached 33.3% success. [Report](docs/G1-Comparative-Evaluation-2026-09-08.md)                                                                                                                                                     |
| G2             | Targeted tests of learned applicability, role binding, candidate reuse and persistence | Several targeted ablations improved, including learned-precondition composition at 100% versus 0% and binding at 100% versus 75%. Supplied-precondition composition still tied the grounded table. These are task-specific results, not general superiority. [Structural reuse](docs/G2-Structural-Reuse-Evaluation-2026-09-08.md) · [Derived candidates](docs/G2-Derived-Candidate-Evaluation-2026-09-11.md) |
| G2.5–G2.6      | Roles induced from relation position and refined when outcomes conflict                | One-hop induced roles matched supplied roles on the reported tasks; targeted two-hop refinement improved prediction, composition and planning over restricted role conditions. [Structural roles](docs/G2-Structural-Role-Evaluation-2026-09-12.md) · [Role disambiguation](docs/G2-Role-Disambiguation-Evaluation-2026-09-13.md)                                                                             |
| G2 persistence | Full G2 states across five seeds                                                       | Schema v4 reduced mean serialized state from 134,478 to 102,287 bytes (23.94%) with no reported reload differences over 5,000 predictions and 2,250 plans, plus composition and simulation checks. The storage gap to simpler baselines remains. [Report](docs/G2-Persistence-Evaluation-2026-09-10.md)                                                                                                       |
| G3.1           | Indexed prediction access and bounded Replay selection at 1k, 10k and 100k events      | Indexed and full-scan `PredictionResult` payloads matched in all nine scale rows. Event-access work improved by at least 63.49× and p95 latency by at least 20.37×; Replay selection stayed within 128 events. The fixture did **not** execute full graph construction, online learning, candidate discovery or planning at 100k. [Report](docs/G3-Scale-Evaluation-2026-09-13.md)                            |
| G3.2          | Five-seed A→B→A mechanism, cue, readout, scope and label-budget controls                 | Development closed as a negative result: split/merge/dormancy did not beat strong context-subset tables on recovery or retention. A scope audit preserves unchanged scoped validation after broader-parent updates with zero labels and rejects 15/15 in-scope counterexample/role/lineage mutations. Full revalidation tied no-merge at 552/1,440 while using 8,000 more labels; the strong table scored 1,440/1,440 with zero labels. No independent final was spent because the preregistered development gate failed. [Decision report](docs/G3.2-Scope-Expiry-Audit-2026-10-05.md) |

G3.2 development controls now separate candidate lifecycle, unseen-context transfer and return-cue routing. Candidates support some unseen-context predictions, but strong context-subset tables perform better. In a role-free relational return control, default RISA adapts to B but has 0% immediate A-return accuracy; a shared two-hop role projection restores 100% return accuracy in both RISA and simple tables. This isolates an Event/query evidence-routing limitation, without establishing split/merge/dormancy benefit. Opt-in native two-hop readouts now restore 100% immediate return without supplied role labels, matching the strong tables; 720 complete prediction results agree after reload and full-scan reconstruction. This mode is configured before learning with `RisaState(target_role_readout_hops=2)`; the default remains depth one. An opt-in context-conditioned discovery policy now forms candidates in this fixture; query-backed independent adoption on disposable B copies improves partial nuisance transfer, with 400 labels counted per seed. This is not a measured drift benefit. [Discovery report](docs/G3.2-Context-Conditioned-Discovery-2026-10-03.md). A seven-arm online control with a shared 1,200-label cap now executes merge adoption and parent dormancy. Immediate transfer matches no-merge, then disappears as evidence updates invalidate adoption; strong subset tables retain correct answers without adoption labels. [Online ablation report](docs/G3.2-Role-Online-Ablation-2026-10-03.md). Opt-in reactivation of unchanged validated parents repairs a transient fallback gap after merge expiry (16/120 → 48/120 first-update A nuisance answers), without extra labels; A2 exit still fails and strong tables remain better. [Reactivation report](docs/G3.2-Orphaned-Dormancy-2026-10-03.md). A fixed-budget revalidation control increases pre-update nuisance correctness to 552/1,440, but no-merge matches that result using fewer labels (14,000 versus 22,000 across five seeds); strong subset tables score 1,440 without adoption labels. [Revalidation cost report](docs/G3.2-Revalidation-Budget-2026-10-05.md). No independent G3.2 final evaluation has run. See the [relational cue report](docs/G3.2-Relational-Return-Cue-2026-10-03.md), [G3.2 protocol](docs/G3.2-Drift-Protocol.md) and [current roadmap](docs/ROADMAP.md).

</details>

### Research status / 研究の現在地 / 研究现状

- **English.** G3.4 compared four arms in 12 independent worlds. Candidates and the dependency-preserving incremental table each solved 192/192 novel positives at the final checkpoint. RISA without candidates solved 48/192. All had zero false accepts. Candidates improved search and cost more overall than the table, leaving the registered cost gate unmet. [Independent comparison](docs/G3.4-Candidate-Value-Results.md)
- **日本語。** G3.4で独立12 worldの4方式を比較しました。最終時点で候補ありと依存を保つ差分因子化表は各192/192件、候補なしは48/192件の未知正例を解きました。全方式の誤受理はゼロでした。候補は検索を短縮しましたが、総費用は表を上回り、事前の費用基準は未達でした。 [独立比較](docs/G3.4-Candidate-Value-Results.md)
- **简体中文。** G3.4在12个独立世界对比四种方案。最终阶段，开启候选及保留依赖的增量因子表均解出192/192个未见正例，关闭候选解出48/192。各方案均无误接受。候选降低搜索开销，总成本高于因子表，未通过预注册成本门槛。 [独立对照](docs/G3.4-Candidate-Value-Results.md)

🟢 [Done] In 24 worlds with fixed layout and roles, scoped revalidation reduces post-change rule checks by 93–98% with exact results and restore. Silent drift is detected when the distinguishing observation arrives two ticks after the change. Total CPU gains vary between runs. / 配置と役割を固定した24 worldで、範囲付き再検証は完全結果と保存復元を維持し、変更後の規則検査を93〜98%減らしました。未通知の変化は2時点後に識別できる観測が届いて検出しました。総CPUの優劣は実行間で入れ替わりました。 / 在固定布局和角色的24个世界中，按范围复验保持完整结果与恢复一致，变化后的规则检查减少93–98%。无通知变化在两时点后收到区分性观测时检出。总CPU优劣随运行变化。 [Scoped revalidation / 範囲付き再検証 / 按范围复验](docs/G3.4-Scoped-Revalidation.md)

🔴 [Later] In G4, vary layout, initial and boundary conditions, and transition mechanism separately. / G4では配置・初期と境界条件・遷移規則を別々に変えて転移を測ります。 / G4分别改变布局、初始与边界条件以及转移机制来评估迁移。 [Transfer design / 転移の評価設計 / 迁移评估设计](docs/ROADMAP.md#transfer-across-conditions-and-mechanisms)

🔴 [Later] Compare keeping all evidence resident with loading versioned evidence on demand while retaining learned rules. Measure behavior with missing and stale evidence and charge archive, retrieval and verification costs. / 学習規則を保持したまま、全根拠の常駐と版付き根拠の必要時取得を比較します。根拠欠落や旧版での判断を測り、アーカイブ・取得・検証の費用を計上します。 / 保留学得规则，对比证据全部常驻与带版本的按需读取。评估证据缺失及陈旧时的判断，并计入归档、检索及验证成本。 [Research design / 研究計画 / 研究设计](docs/ROADMAP.md#on-demand-evidence)

🔴 [Later] Test whether reducing case-specific detail before or after learning affects transfer, and whether versioned summaries help reconstruct long Event histories within a fixed read budget. / 学習前と学習後に個別事例への依存を減らす場合の転移を比較し、限られた読出し予算で版付き要約が長いEvent履歴の再構成に役立つかを調べます。 / 对比学习前后减少个案依赖对迁移的影响，检验带版本摘要能否在固定读取预算下帮助重建长Event历史。 [Selective retention / 選択的保持 / 选择性保留](docs/ROADMAP.md#selective-retention-after-learning)

<a id="g33-capacity"></a>

#### G3.3 capacity at 100,000 Events / G3.3の10万Event処理 / G3.3十万Event处理

- **English.** The capacity workload runs graph construction, learning and candidate discovery, followed by planning, saving and cold restore. It completed in 40.314 s under the 45 s cap in one optimized run. A later series timed out in all three attempts. After the Event export change, three trials completed in 29.519–30.103 s with 36/36 correct predictions and exact reload. The bounded-vocabulary workload produced zero learned candidates. Stability across a wider range of loads remains open.
- **日本語。** 容量測定はグラフ構築・学習・候補発見から計画・保存・冷復元までを通します。最適化後の単発では45秒上限に対して40.314秒で完了し、別の反復では3回とも時間超過でした。Eventの書き出し変更後の3回は29.519〜30.103秒で完了し、合計36/36件の正答と復元一致を確認しました。語彙を限定した負荷で学習候補は0件でした。幅広い負荷での安定性は引き続き確認します。
- **简体中文。** 容量测试覆盖图构建、学习与候选发现，以及规划、保存和冷恢复。优化后一次运行在45秒上限内以40.314秒完成。后续另一组三次均超时。修改Event导出后，三次运行均在29.519–30.103秒完成，共36/36个正确预测且恢复一致。固定词表负载产生的已学候选为零，更广负载下的稳定性仍待核验。

[Completed optimized run / 最適化後の完了結果 / 优化后完成记录](docs/G3.3-Incremental-Scale-Evaluation-2026-10-07.md) · [Timeouts / 時間超過 / 超时记录](docs/Scale-Stability-2026-10-09.md) · [Post-export repetitions / 書き出し変更後の反復 / 修改导出后的复测](docs/Post-Export-Stability-2026-10-09.md)

### Project assessment / 現状の総評 / 项目总评

**English.** RISA preserves evidence through corrections and restoration. In 12 sparse worlds with competing transitions, it learned complete plans from two-Event fragments and solved 96/96 unseen combinations with zero false accepts. The dependency-preserving table matched that quality and used 29% less storage, while the learned plans took about half the search CPU.

**日本語。** RISAは訂正・復元をまたいで根拠を追跡できます。遷移署名が競合し観測が疎な12 worldで、2 Eventずつの断片から計画を学び、未知の組合せ96/96件を誤受理ゼロで解決しました。因子化表も同じ正答数で保存量は29%小さく、検索CPUは学習した計画の方が約半分でした。

**简体中文。** RISA能在更正和恢复后追溯证据。在12个转换签名竞争且观测稀疏的世界中，从双Event片段学习完整计划，解决了96/96个未见组合，误接受为零。保留依赖的因子化表正确数相同，存储少29%；学得计划的搜索CPU约为表的一半。

[Competing-signature evaluation / 署名競合の評価 / 签名竞争评估](docs/G3.4-Competing-Signatures-2026-12-12.md) · [Initial discovery evaluation / 候補発見の初期評価 / 初次发现评估](docs/G3.4-Discovered-Plans-2026-12-12.md)

<details>
<summary>G3.4 experiments / G3.4の実験 / G3.4 实验</summary>

**Evidence / 根拠 / 证据.** Shared-resource replay preserved state, evidence and revisions while reducing measured CPU by 14.1–77.8%. Swapping observations changed ticket-dependent accuracy from 128/128 to 0/128. Independent controls stayed at 128/128. / 共有資源の再生は状態・根拠・版を保持し、測定CPUを14.1〜77.8%削減しました。観測の差し替えでticket依存の正答は128/128から0/128に変化し、非依存は128/128のままでした。 / 共享资源重放保留状态、证据和版本，实测CPU降低14.1–77.8%。交换观测使依赖凭证的正确数从128/128降到0/128，无依赖时保持128/128。

**G3.4 update / 追試結果 / 复测结果.** With action coverage held equal, the factorized table solved all valid unseen paths at 48 Events and RISA at 96. Neither candidate enabling nor two-step macro transfer showed a candidate gain. The three arms had zero false accepts. / action族を均等に提示した追試では、未知の正例を因子化表は48 Event、RISAは96 Eventで全件解決しました。候補の追加利得は2段macroでも確認されず、全方式で誤受理0でした。 / 动作族均衡时，因子化表在48 Event、RISA在96 Event解出所有未见正例。两步宏同样无候选增益，各方案误接受为零。 [Balanced transfer / 均等提示での転移 / 均衡迁移](docs/G3.4-Balanced-Transfer-2026-12-05.md)

**Early transfer / 初期転移 / 早期迁移.** Fresh controls identify minimum support at 24 Events and adoption score at 48 as the bottlenecks. Joint grounding still rejects role and identity counterexamples. / 新しい対照で24 Eventは支持件数、48 Eventは採用スコアが制約と分かり、joint接地は役割・identity反例を棄却しました。 / 新对照中24 Event受最小支持量制约，48 Event受采纳分数制约；联合接地拒绝角色与身份反例。 [Early transfer attribution / 切り分け / 归因](docs/G3.4-Early-Transfer-2026-12-06.md)

**Primitive validation / Primitive独立検証 / 原语独立验证.** Explicit verification pins each adoption signal to observation sources, IDs and revisions. A correction invalidates the linked panels. At 48 training Events per world, a separate factorial generator measured 64/64 valid unseen paths versus 0/64 without the signal, with zero false accepts among 1,088 negatives. / 明示的な採用検証に観測の由来・ID・版を記録し、訂正時は該当する検証を失効させます。各worldで48 Eventを学習した結果、別の組合せ生成器では未知の正例が0/64から64/64に改善し、負例1,088件の誤受理は0件でした。 / 显式验证为采纳信号记录观测来源、ID和版本，更正时使关联验证失效。每个世界用48个Event训练后，另一套析因生成器上的未见正例从0/64提升至64/64，1,088个负例均未被误接受。 [Provenance and transfer / 観測の由来と転移 / 来源与迁移](docs/G3.4-Primitive-Provenance-2026-12-10.md)

[Shared-resource replay / 共有資源再生 / 共享资源重放](docs/G3.4-Shared-Resource-Replay-2026-12-04.md) · [Episode observation / 途中観測 / 中间观测](docs/G3.4-Episode-Observation-2026-12-03.md) · [Independent growth / 独立成長曲線 / 独立增长曲线](docs/G3.4-Independent-Growth-2026-12-05.md)


**Transfer to longer plans / 長い計画への転移 / 长计划迁移.** From two-step training episodes, the planner solved all 12 valid four-, six- and eight-step cases in each arm. Candidate reuse saw no adoption opportunity. / 最大2手の学習から、4・6・8手の正例12件を各方式で全件解決しました。採用済み候補の適用機会はありませんでした。 / 从最长两步的训练中，各方案均解决了4、6、8步的全部12个正例。本实验中未出现已采纳候选的适用机会。 [Depth transfer / 深さ別の評価 / 深度迁移](docs/G3.4-Depth-Transfer-2026-12-11.md)

**Shared-resource order / 共有資源の順序 / 共享资源顺序.** Candidate execution now preserves exclusive-state updates. In the fixed long-plan control, invalid order acceptance fell from 12/12 to zero. / 候補実行が排他状態の更新を保持し、固定した長い計画の対照で誤順序の受理が12/12から0件になりました。 / 候选执行保留互斥状态更新，固定长计划对照中错误顺序的接受由12/12降至零。 [Order evaluation / 順序の評価 / 顺序评估](docs/G3.4-Candidate-Order-2026-12-11.md)

**Long-candidate adoption / 長い候補の採用 / 长候选采纳.** Four supplied hypotheses passed independent adoption panels and raised valid solutions from 64 to 96/96 on a separate panel. The guarded table also solved 96/96. / 事前定義した仮説4件が独立採用検証を通過し、別の測定で正例が64から96/96に改善しました。依存条件付き因子化表も96/96でした。 / 四个预设假设通过独立采纳验证，另设测量面板上的正例由64提升至96/96，保留依赖的因子化表也达到96/96。 [Adoption evaluation / 採用の評価 / 采纳评估](docs/G3.4-Long-Candidate-Adoption-2026-12-11.md)

**Resource precheck / 資源事前検査 / 资源预检.** For candidates of at least four steps, numeric infeasibility can skip candidate execution. The low-resource panel reduced transition checks from 576 to 352 with exact outputs. / 4手以上の候補で資源条件を満たせないことが確定した場合、候補実行を省きます。資源不足の対照で遷移検査は576→352、完全結果は一致しました。 / 至少四步的候选若确定不满足数值资源条件，则跳过候选执行。低资源对照的转换检查从576降至352，完整结果一致。 [Precheck evaluation / 事前検査の評価 / 预检评估](docs/G3.4-Long-Candidate-Adoption-2026-12-11.md#resource-precheck--資源事前検査--资源预检)

**Precheck break-even / 事前検査の費用回収 / 预检成本回收.** In fixed 4-, 8- and 12-step workloads, numeric precheck improved median search from 25% resource failures and median total from 50% across all lengths. Missing initial states now bypass candidate execution. / 固定した4・8・12手の負荷では、資源不足率25%以上で検索中央値、50%以上で保存復元込み中央値が全長で改善しました。初期状態の前提が欠ける候補は実行を省きます。 / 固定4、8、12步负荷下，不足率达到25%时各长度的搜索中位数改善，达到50%时总成本中位数改善。缺少初始状态前置条件时跳过候选执行。 [Break-even evaluation / 費用回収の評価 / 成本回收评估](docs/G3.4-Resource-Precheck-Break-Even-2026-12-11.md)

**Failure position / 失敗位置 / 失败位置.** Numeric precheck now uses one scratch dictionary per candidate. At low failure rates, late resource failures can reduce search work; total savings were unconfirmed. / 資源事前検査では候補ごとに作業用辞書を1つ使います。低不足率でも後半の資源不足では検索を減らせましたが、総費用削減は確認できませんでした。 / 数值预检每个候选只使用一个临时字典。低失败率下后期资源失败可减少搜索，整体成本节省未证实。 [Failure-position evaluation / 失敗位置の評価 / 失败位置评估](docs/G3.4-Precheck-Failure-Position-2026-12-11.md)

**Adaptive precheck / 適応事前検査 / 自适应预检.** Single-execution adaptation preserved complete results and snapshots under shifts within one world. Search and decision savings over fixed on did not replicate across hash seeds. / 同一world内の負荷変化で単一実行の適応方式を比較し、完全結果と保存復元の一致を確認しました。固定オンに対する検索・判断の短縮はhash seed間で再現しませんでした。 / 同一世界内负荷变化时，单次执行自适应方案保持完整结果与快照一致，但相对固定开启的搜索和决策节省未在不同哈希种子间复现。 [Evaluation / 評価 / 评估](docs/G3.4-Single-Execution-Precheck-2026-12-12.md)

</details>

### Progress and open questions / 進捗と課題 / 进展与待解问题

*Reviewed 2026-12-15 / 2026年12月15日確認 / 2026年12月15日核对*

| Status | English | 日本語 | 简体中文 |
| --- | --- | --- | --- |
| 🟢 [Done] | **Early transfer diagnosis.** Minimum support limited the learned Primitives at 24 Events, and the adoption score limited them at 48. Joint grounding continued to reject role and identity counterexamples in the measured worlds. | **初期転移の切り分け。** 24 Eventでは支持件数、48 Eventでは採用スコアが通常Primitiveの利用を制約しました。検証したworldでは、役割・identityの反例をjoint接地で棄却できました。 | **早期迁移归因。** 24个Event时受最小支持量限制，48个Event时受采纳分数限制。测试world中，联合接地仍能拒绝角色和身份反例。 |
| 🟢 [Done] | **Transition verifier.** At 48 training Events, verified signals improved valid unseen solutions from 0/32 to 32/32 with zero false accepts. Contradictory observations produced zero new adoptions. All 2,880 results matched after cold reload. | **遷移検証器。** 48学習Eventの隔離実験で、検証信号により未知の正例が0/32から32/32に改善し、誤受理は0件でした。矛盾する観測では新規採用0件。冷復元後も2,880件の完全結果が一致しました。 | **转换验证器。** 48个训练Event的隔离实验中，验证信号使未见正例从0/32增至32/32，误接受为零。冲突观测未触发新采纳。冷恢复后2,880条完整结果一致。 |
| 🟢 [Done] | **Versioned adoption evidence.** The adoption threshold remains 0.55. Corrected worlds matched a full recheck, including plan evidence and canonical snapshots after restore. The four observed corrections each invalidated one of 16 panels. | **採用根拠の版管理。** 採用閾値は0.55のままです。4件の訂正は各16パネル中1件を失効させ、根拠込みの計画結果と復元後の保存内容は全件再検証と一致しました。 | **采纳证据的版本管理。** 采纳阈值维持0.55。4次更正各使16组验证中的1组失效，带证据的规划结果与恢复后快照均与全量复验一致。 |
| 🟢 [Done] | **Long-plan discovery.** Opt in with `RisaState(enable_long_candidate_discovery=True)`. In two fixed rule families, 2,304 complete results and 48 snapshots matched after restore and across two hash seeds. | **長い計画の発見。** `RisaState(enable_long_candidate_discovery=True)` で有効化します。固定した2種の規則で、復元後と2つのハッシュ設定間で完全結果2,304件と保存48件が一致しました。 | **长计划发现。** 用 `RisaState(enable_long_candidate_discovery=True)` 启用。固定的两种规则中，恢复后及两种哈希种子间2,304份完整结果和48份快照一致。 |
| 🟢 [Done] | **Competing signatures.** Reuse training state in adoption trials. Validation CPU fell 36%, with 2,688 complete outputs and 48 snapshots matching. | **競合署名。** 採用試行で訓練状態を共有しました。検証CPUが36%減り、完全結果2,688件と保存48件が一致しました。 | **竞争签名。** 采纳试验复用训练状态，验证CPU减少36%，2,688份完整结果及48份快照一致。 |
| 🟢 [Done] | **[Offline rehearsal](docs/G3.4-Offline-Rehearsal-2026-12-14.md).** With stable demand, two validation slots matched all four at 48/48, saving 18–29% CPU. A full shift gave 0/48. | **[オフライン再生](docs/G3.4-Offline-Rehearsal-2026-12-14.md)。** 需要が安定した場合は検証2枠で全4枠と同じ48/48件を解決し、CPUが18〜29%減りました。需要が総入れ替えになると0/48件でした。 | **[离线重放](docs/G3.4-Offline-Rehearsal-2026-12-14.md)。** 需求稳定时，两个名额与四个名额同为48/48，CPU减少18–29%。需求完全切换时为0/48。 |
| 🟢 [Done] | [Plan payback](docs/G3.4-Plan-Payback-2026-12-14.md). In four worlds with matched quality, replay crossed the table between 896 and 3,584 queries per world with one cold start or with verified saves. Frequent ordinary saves did not recover within the tested range. | [候補の費用回収](docs/G3.4-Plan-Payback-2026-12-14.md)。品質が一致した4 worldでは、初回だけ冷復元する場合と保存検証を再利用する場合に、896〜3,584件の間で候補方式が表の総CPUを下回りました。通常の定期保存では測定範囲で回収できませんでした。 | [候选回本](docs/G3.4-Plan-Payback-2026-12-14.md)。质量相同的四个世界中，仅冷启动一次或复用保存验证时，候选在896至3,584次查询间回本。普通定期保存未在测量范围内回本。 |
| 🟢 [Done] | [Numeric dependencies](docs/G3.4-Numeric-Candidate-Links-2026-12-15.md). A stage-by-stage audit inspired by SADL found a gap in chain discovery. An optional numeric link recovered 48/48 resource-only plans with zero false accepts. | [数値依存](docs/G3.4-Numeric-Candidate-Links-2026-12-15.md)。SADLを参考に処理段階を比較し、候補生成で数値依存が落ちる箇所を特定しました。任意の数値接続で資源のみの正例48/48件を解決し、誤受理はゼロでした。 | [数值依赖](docs/G3.4-Numeric-Candidate-Links-2026-12-15.md)。借鉴SADL的分阶段诊断，定位计划发现阶段的数值依赖丢失。可选数值连接解出48/48个仅资源正例，误接受为零。 |
| 🟢 [Done] | [Mixed dependencies and changing snapshots](docs/G3.4-Mixed-Numeric-Payback-2026-12-15.md). Across three epochs, numeric links solve 108/108, state links 54/108 and the table 108/108. With equal quality, payback occurs between 1,392 and 5,568 queries per world. Reuse paired resamples and apply normalized steps directly. | [混在依存と変化する保存](docs/G3.4-Mixed-Numeric-Payback-2026-12-15.md)。3区間の正答は数値接続あり108/108件、なし54/108件、因子化表108/108件でした。同等品質でworldあたり1,392〜5,568件の間に費用を回収しました。再標本化を共有し、候補の遷移を直接適用します。 | [混合依赖与变化快照](docs/G3.4-Mixed-Numeric-Payback-2026-12-15.md)。三个阶段中，开启数值连接解出108/108，关闭为54/108，因子化表为108/108。同等质量时每个世界在1,392至5,568次查询间回本。共享配对重采样并直接执行候选转换。 |
| 🟢 [Done] | [Incremental factorized table](docs/G3.4-Incremental-Table-Payback-2026-12-15.md). Table construction drops from 479–482 to 5.6–6.8 ms with exact results and snapshots. Use the incremental table in subsequent payback studies. Numeric plans have a clear advantage at the measured 16,704 queries per world. | [因子化表の差分更新](docs/G3.4-Incremental-Table-Payback-2026-12-15.md)。完全結果と保存内容を維持し、表構築CPUを479〜482 msから5.6〜6.8 msに削減しました。今後の費用比較は差分表を使います。数値候補の明確な利点はworldあたり16,704件で確認しました。 | [因子化表增量更新](docs/G3.4-Incremental-Table-Payback-2026-12-15.md)。完整结果与快照一致，建表CPU由479–482降至5.6–6.8毫秒。后续回收比较使用增量表。每个世界16,704次查询时数值候选优势明确。 |
| 🟢 [Done] | [Scene-level validation](docs/G3.4-Scene-Views-2026-12-15.md). With four positive scenes per signature per split, 22/24 candidates passed. Five gave 24/24. Counting copies separately inflated confidence. | [場面単位の採用検証](docs/G3.4-Scene-Views-2026-12-15.md)。署名・検証区分ごとに正例4場面で22/24件、5場面で24/24件を採用しました。複製を別件と数えると確信度を過大評価しました。 | [按场景验证](docs/G3.4-Scene-Views-2026-12-15.md)。每签名每阶段四个正例场景时采纳22/24，五个时为24/24。把副本单独计数会高估置信度。 |
| 🟢 [Done] | Under biased training, changing only the indicator exposed a false prerequisite. False accepts fell from 24 to 0 and valid solutions from 96 to 48. Reusing identical inputs reduced paired validation calls by 48%. | 偏った学習条件で表示だけを変え、誤った前提を検出しました。誤受理は24→0件、正答は96→48件でした。同一入力の再利用で対の検証検索を48%削減しました。 | 在有偏训练下只改变指示灯，发现错误前提。误接受从24降到0，正例解出数从96降到48。复用相同输入使成对验证的搜索次数减少48%。 |
| 🟢 [Done] | [Permission recovery](docs/G3.4-Permission-Recovery.md). Observing both edges around a bad prerequisite restores valid answers from 72/144 to 144/144 with zero false accepts. Reuse the baseline while the active candidate set is unchanged, cutting validation calls 10%. | [許可条件の回復](docs/G3.4-Permission-Recovery.md)。誤った前提を含む遷移の前後を再観測すると、正答が72/144から144/144に戻り、誤受理はゼロでした。有効な候補集合が同じ間は基準結果を再利用し、検証検索を10%削減しました。 | [恢复许可前提](docs/G3.4-Permission-Recovery.md)。重观测错误前提步骤前后的转移后，正确数由72/144恢复至144/144，误接受为零。在生效候选集合相同时复用基线，验证搜索减少10%。 |
| 🟢 [Done] | Appending observations to the table leaves 36 false accepts. Rebuilding with superseded observations excluded restores quality. At 5,376 queries per world, rebuilt candidates use about 35% less total CPU than the rebuilt table. | 表への追記では誤受理36件が残りました。旧記録を除いて再構築すると品質が回復し、worldあたり5,376検索では候補方式の総CPUが再構築した表より約35%少なくなりました。 | 仅追加观测的表仍有36个误接受。排除被替代记录并重建后恢复质量，每世界5,376次查询时重建候选方案总CPU比重建表约少35%。 |
| 🟢 [Done] | [Blind permission repair](docs/G3.4-Blind-Permission-Repair.md). Infer 16 of 32 disputed prerequisites and identify all 64 superseded support IDs across 16 worlds. Valid answers rise from 128/384 to 256/384, and false accepts fall from 128 to zero. With 256 unrelated Events, selective invalidation cuts row-update CPU about 96% and total CPU about 2–3%. | [許可条件の推定と部分失効](docs/G3.4-Blind-Permission-Repair.md)。独立16 worldで、争点32条件のうち16件と、失効すべき根拠64件すべてを特定しました。正答は128/384から256/384、誤受理は128件から0件。無関係Eventが256件の条件では、部分失効で表更新CPUを約96%、総CPUを約2〜3%削減しました。 | [推断许可并局部失效](docs/G3.4-Blind-Permission-Repair.md)。16个独立世界中确定32个争议前提中的16个及全部64条失效证据。正确数从128/384升至256/384，误接受由128降至零。256条无关Event时，局部失效使行更新CPU约降96%，总CPU约降2–3%。 |
| 🟢 [Done] | [Targeted observations and delayed refutation](docs/G3.4-Targeted-Permission-Observations.md). In 12 worlds, discriminate among three hypotheses with 38 instead of 76 additional units. Valid answers rise from 216/288 to 224/288. | [追加観測の選択と遅延反例](docs/G3.4-Targeted-Permission-Observations.md)。12 worldの3候補条件で、候補を識別する観測を選び、追加費用は76→38単位、正答は216/288→224/288件になりました。 | [定向观测与迟到反例](docs/G3.4-Targeted-Permission-Observations.md)。12个世界各有三个候选前提。选择有区分力的观测后，追加成本由76降至38单位，正确数由216/288升至224/288。 |
| 🟢 [Done] | Late refutation removes all 64 false accepts in both policies and retains unrelated support. At 256 unrelated Events, selective inference and update use 0.63–1.14 ms versus 15.88–18.07 ms for full rebuilding. | 遅延反例の処理で両方式の誤受理64件を解消し、無関係な根拠を保持しました。無関係Eventが256件の条件で推定・更新CPUは部分0.63〜1.14 ms、全再構築15.88〜18.07 msでした。 | 收到迟到反例后，两种策略均消除全部64个误接受并保留无关证据。256个无关Event时，局部推断与更新用0.63–1.14毫秒，全量重建用15.88–18.07毫秒。 |
| 🟢 [Done] | [Conjunctive recovery](docs/G3.4-Conjunctive-Permission-Recovery.md). After withdrawal, targeted observation recovers 256/288 versus 248/288 for fixed order, using 22 versus 37 additional units. Role, identity and resource controls have zero false accepts. | [連言の再学習](docs/G3.4-Conjunctive-Permission-Recovery.md)。撤回後の正答は観測の判別方式で256/288、固定順で248/288でした。追加費用は22対37単位で、役割・identity・資源の反例に誤受理はありませんでした。 | [合取前提恢复](docs/G3.4-Conjunctive-Permission-Recovery.md)。撤回后定向观测解出256/288，固定顺序为248/288，追加成本为22比37单位。角色、身份和资源反例均无误接受。 |
| 🟢 [Done] | At 256 unrelated Events, selective recovery processes 20 affected supports versus 1,172 for rebuilding and preserves results and snapshots. The discriminating-only menu costs the targeted policy three extra units for equal final coverage. | 無関係Eventが256件の条件で、部分更新は支持Eventを20件処理し、全再構築は1,172件処理しました。完全結果と保存は一致しました。区別可能な候補だけの条件では、判別方式が同じ正答数に3単位多く使いました。 | 有256个无关Event时，局部更新处理20条支持，全量重建处理1,172条，完整结果及快照一致。仅提供可区分观测时，定向策略为相同覆盖多花三个单位。 |
| 🟢 [Done] | [Lookahead for wider prerequisites](docs/G3.4-Wide-Permission-Lookahead.md). In 16 worlds, two-step lookahead solves 336/384 versus 320/384 for one-step and 304/384 for fixed order. Additional observation costs are 34, 30 and 50 units. | [3条件以上の前提と先読み](docs/G3.4-Wide-Permission-Lookahead.md)。独立16 worldで、先読みは336/384、1手選択は320/384、固定順は304/384件を解決しました。追加観測は順に34、30、50単位でした。 | [多条件前提与前瞻](docs/G3.4-Wide-Permission-Lookahead.md)。在16个独立世界中，两步前瞻解出336/384，单步320/384，固定顺序304/384。追加观测成本依次为34、30、50单位。 |
| 🟢 [Done] | Under a two-predicate cap, the same observations leave every disputed rule withheld at 256/384. All arms have zero false accepts and exact persistence checks. | 上限2条件では同じ観測でも争点の規則をすべて保留し、256/384件でした。全方式で誤受理ゼロ、保存復元は一致しました。 | 两条件上限收到相同观测后仍暂缓全部争议规则，正确数为256/384。所有方案误接受为零，保存恢复完全一致。 |
| 🟢 [Done] | [Independent rule intervention](docs/G3.4-Independent-Rule-Interventions.md). In six worlds, repeating a correlated observation leaves 48 false accepts. Varying only the hidden requirement in one matched pair reduces them to zero and raises verified answers from 96/144 to 144/144. | [独立介入による規則の検証](docs/G3.4-Independent-Rule-Interventions.md)。6 worldで相関した観測を追加しても誤受理48件が残りました。対照1組で隠れた前提だけを変えると誤受理は0件になり、根拠まで正しい正答が96/144から144/144件に増えました。 | [独立干预验证规则](docs/G3.4-Independent-Rule-Interventions.md)。六个世界中重复相关观测仍有48个误接受。用一组对照只改变隐藏前提后误接受降为零，证据正确的正例由96/144增至144/144。 |
| 🟢 [Done] | [Confirmation policies](docs/G3.4-Confirmation-Policies.md). With the same cap in 12 worlds, learned rules with automatic confirmation solve 288/320, reserved confirmation 240/320, and no confirmation 256/320. Follow-up costs are 8, 24 and 24 units. False accepts are 0, 0 and 64. | [前提条件の確認](docs/G3.4-Confirmation-Policies.md)。独立12 worldで予算上限を揃えた学習規則の正答は、自動288/320、予約240/320、確認なし256/320件でした。追加費用は順に8、24、24単位、誤受理は0、0、64件でした。 | [前提确认策略](docs/G3.4-Confirmation-Policies.md)。12个独立世界在相同预算上限下，学习规则自动确认解出288/320，预约240/320，不确认256/320。追加成本依次为8、24、24单位，误接受为0、0、64。 |
| 🟢 [Done] | A frozen authored template reaches 256/320 with automatic confirmation. It can be withheld on a counterexample. Learning can recover the extra predicate. Both confirmation policies withhold under unobservability. | 固定した手書き規則は自動確認で256/320件でした。反例時は手書き規則を保留し、学習規則は追加条件を獲得できます。観測不能の場合は両確認方式が保留しました。 | 固定手写模板在自动确认下解出256/320。遇到反例可暂缓，学习规则可获得额外前提。不可观测时两种确认策略均暂缓。 |
| 🟢 [Done] | [Versioned independent confirmation](docs/G3.4-Versioned-Independent-Confirmation.md). Both policies verify 752/896 in 32 worlds. Independent confirmation reduces false accepts from 48 to 16, increases false withholdings from 48 to 112, and uses 104 versus 44 follow-up units. | [版を追跡する独立再確認](docs/G3.4-Versioned-Independent-Confirmation.md)。32 worldで両方式とも正答752/896件でした。独立再確認は誤受理を48→16件に減らし、誤った保留は48→112件、追加費用は44→104単位になりました。 | [版本化独立复验](docs/G3.4-Versioned-Independent-Confirmation.md)。32个世界中两种方式均验证752/896。独立复验误接受由48降至16，误暂缓由48升至112，追加成本由44升至104单位。 |
| 🟢 [Done] | Replace an entire observation pair on a newer revision and preserve the accepted revision in the proof. The recheck rejects stale replays and does not count two reports from the same origin. Errors shared across apparently independent origins remain. | 新版で観測対を丸ごと置き換え、採用根拠の版を記録しました。旧版の再送と同じ由来の重複支持を棄却します。別由来に見える共通の誤りは残りました。 | 新版整体替换观测对，证据记录采纳版本。拒绝旧版重发，同源重复报告不算独立支持。表面独立来源的共同错误仍存在。 |
| 🟠 [Next] | Compare when to request fresh independent evidence using known source dependencies, the risk of a false accept and the cost of withholding. Include incomplete source metadata and common-mode errors. | 由来の依存関係、誤受理のリスク、保留の費用に応じて新しい独立観測を集める条件を比較します。由来の情報が不完全な場合と共通の誤りも含めます。 | 比较如何根据来源依赖、误接受风险和暂缓代价决定是否获取新的独立观测，纳入来源信息不完整及共同错误。 |
| 🔴 [Later] | Revisit adaptive prechecks after profiling the learned plans. Check repeated 100k runs before attempting 1M. | 学習した計画で費用を測ってから適応事前検査を再検討します。100万件への拡張前に10万件での安定性を確認します。 | 测量学得计划的开销后再评估自适应预检。扩至百万条前先验证十万条的稳定性。 |

🟢 [Done] In six receiving worlds, local correction recovered 136/136 valid unseen combinations after a resource change, versus 76/136 for fixed transfer, scratch learning and the factorized table. All four had zero false accepts. With later demonstrations all four reached 136/136, with higher total CPU for transfer. Compact transfer archives preserve exact results and proofs while saving 40–48% of snapshot bytes. / 移植先6 worldでは資源条件の変更後、局所訂正が未知組合せの正例136/136件を解決し、固定移植・一からの学習・因子化表は76/136件でした。全方式で誤受理はゼロでした。実演追加後は全方式136/136件となり、移植の総CPUは上回りました。移植用の保存を絞り、完全結果・根拠を維持して保存量を40〜48%減らしました。 / 在六个接收世界中，资源条件变化后局部更正解出136/136个未见正例，冻结迁移、从头学习和因子表均为76/136。四种方案均无误接受。补充示范后均达到136/136，迁移总CPU更高。精简迁移归档完整保留结果与证据，快照减少40–48%。 [Validated rule transfer / 検証済み規則の移植 / 已验证规则迁移](docs/G4.3-Validated-Rule-Transfer.md)

🟢 [Done] With two verification slots in 48 worlds, ranking from supports and counterexamples solved 822/864 held-out positives, versus 552/864 for support count and 270/864 for current order. All three had zero false accepts. When observations of the return were sparse and noisy, local ranking recovered 30/72 versus 36/72 for support count. / 48 world・検証2枠で、支持・反例による局所順位付けは未知の正例822/864件を解決し、支持件数順は552/864件、現行順は270/864件でした。全方式で誤受理はゼロでした。復帰時に観測が疎で誤報もある場合は、局所順位付け30/72件、支持件数順36/72件でした。 / 在48个世界、两个验证名额下，基于支持与反例的局部排序解出822/864个留出正例，支持计数为552/864，现行顺序为270/864。所有方案均无误接受。返回时观测稀疏且有误报，局部排序为30/72，支持计数为36/72。 [Local rule ranking / 局所順位付け / 局部规则排序](docs/G5-Local-Rule-Ranking.md)

🟢 [Done] In 12 fixed worlds, the controlled multilingual Event adapter reused English Primitives for 108/108 unseen positives in Japanese and 108/108 in Simplified Chinese, with zero false accepts. Both shared approaches needed zero target-language observations versus five per world and language for separate learning. Direct conversion saved 30.5–31.4% adapter CPU versus controlled English translation, and complete results, proof revisions and snapshots agreed. / 事前固定12 worldで、制御文法の共通Eventアダプターは英語Primitiveを再利用し、日本語と簡体字中国語で未知正例を各108/108件解決しました。誤受理はゼロでした。対象言語の観測は共通化2方式でゼロ、言語別学習で各world・言語5件でした。直接変換は英語翻訳先行から変換CPUを30.5〜31.4%削減し、完全結果・根拠の版・保存が一致しました。 / 在12个预先固定的世界中，受控语法的共享Event适配器复用英语Primitive，日语和简体中文各解出108/108个未见正例，误接受为零。两种共享方案均需要零条目标语言观测，按语言学习每世界每语言需五条。相比先译成英语，直接转换的适配CPU减少30.5–31.4%，完整结果、证据版本和快照一致。 [Multilingual Event transfer / 多言語Event転移 / 多语言Event迁移](docs/G3.4-Multilingual-Events.md)

🟢 [Done] A human-annotated alarm corpus audit across 21 worlds separated conversion holds from 42 deliberate transfer failures. With nine development-sourced additions, direct Event conversion solved 64/126 positives, versus 52/126 with a supplied English pivot and 84/126 with Events from human annotations. Conversion holds fell from 54 to 20, with zero false accepts and exact cold results, proof revisions and re-saves. Direct conversion used about 8.5% more total CPU than the supplied pivot. / 人手注釈付きの発話を使った21 worldの監査で、変換保留と、学習範囲外の操作による転移失敗42件を分離しました。開発分割の9語追加後の正答は、共通Event 64/126件・英語対訳52/126件・人手注釈由来Event 84/126件です。変換保留は54件から20件に減り、誤受理はゼロで、完全結果・根拠の版・再保存は冷復元後も一致しました。共通Eventの総CPUは英語対訳方式より約8.5%多くなりました。 / 使用人工标注闹钟话语的21世界审计，将转换暂缓与训练范围之外的42次预设迁移失败区分开。加入九条源自开发集的短语后，共享Event正确64/126，预供英语正确52/126，人工标注生成Event正确84/126。转换暂缓从54降至20，误接受为零，冷恢复后完整结果、证据版本及重存一致。共享Event的总CPU较预供英语高约8.5%。 [Multilingual audit / 多言語監査 / 多语言审计](docs/G3.4-Multilingual-Audit.md)

🟢 [Done] With six review slots per arm in 12 new worlds, retaining only a permitted clause with a disjoint exclusion recovers 24 correct direct requests and reduces conversion holds from 41 to 17. Direct, independently translated English and human-annotation Events solve 55/96, 25/96 and 72/96. A separate-clause check removes all 13 false accepts at the active checkpoint without losing correct answers. Including translation, the English pivot costs 58.6–61.9 CPU seconds versus 0.52–0.70 seconds for direct conversion. / 確認枠を各6件に揃えた新規12 worldで、別範囲だけを除外する場合に許可済みの操作を保持し、共通Eventの正答を24件回復、変換保留を41件から17件に減らしました。正答は共通Event 55/96、独立英訳25/96、人手注釈由来Event 72/96です。二つの肯定範囲による英訳方式の誤受理13件は、残存節の確認でゼロになり、正答を維持しました。翻訳込みの総CPUは英訳方式58.6〜61.9秒、共通Event方式0.52〜0.70秒でした。 / 在12个新世界中，每组各用六个审核名额。保留仅排除另一个范围的获准操作，使直接转换恢复24条正确结果，转换暂缓由41降至17。共享Event、独立英译、人工标注生成Event分别正确55/96、25/96、72/96。剩余子句检查将英译方案在含两个肯定范围指令中的13次误接受降至零，保持正确结果。含翻译的总CPU为英译58.6–61.9秒，直接转换0.52–0.70秒。 [Scoped multilingual comparison / 多言語の範囲比較 / 多语言范围对照](docs/G3.4-Multilingual-Scope.md)

🟢 [Done] In 12 new worlds with eight confirmation slots per checkpoint, source–English clause and entity checks remove all 168 unsafe accepts per healthy checkpoint, covering omitted clauses, changed scopes and wrong same-name IDs. Correct results rise from 84/216 to 101/216, while valid holds rise from 36 to 115. Human-annotation Events solve 192/216, isolating 24 unsupported transfers. The two processes match complete results, proof revisions and cold saves. / 確認8枠を揃えた新規12 worldで、原文と英訳の節・対象IDを照合し、節欠落・範囲変更・同名別対象で規則有効時に生じた誤受理168件をゼロにしました。正答は84/216件から101/216件、正例保留は36件から115件になりました。人手注釈由来Eventは192/216件を解き、転移失敗24件を切り分けました。2プロセスで完全結果・根拠の版・冷復元後の保存が一致しました。 / 在每检查点八次确认的12个新世界中，源译文子句和对象ID对照将规则可用时因子句遗漏、范围变化及同名不同ID造成的168次不安全接受降至零。正确由84/216增至101/216，有效暂缓由36增至115。人工标注Event解出192/216，区分24次训练范围之外的失败。两个进程的完整结果、证据版本及冷恢复存储一致。 [Translation coverage / 原文と英訳の照合 / 源文与译文覆盖](docs/G3.4-Translation-Coverage.md)

🟢 [Done] In ten frozen worlds with three confirmation slots each, fixed order, answerable-first priority and scoped receipt reuse solve 115/720, 243/720 and 291/720, with zero unsafe accepts. Natural positives withheld fall from 225 to 200 with priority. Reuse cuts fresh confirmations from 170 to 152 and recovers its additional CPU at about 11.4–12.9 ms per contact. / 確認3枠を揃えた固定10 worldで、固定順・解ける不一致を優先・範囲付き再利用の正答は115/720、243/720、291/720件で、誤受理はゼロでした。自然文の正例保留は優先順で225件から200件に減りました。再利用で新規確認は170件から152件になり、追加CPUを回収する確認単価は約11.4〜12.9 msでした。 / 在十个固定世界中，每个检查点各有三个确认名额。固定顺序、可解优先及范围内回执复用分别正确115/720、243/720、291/720，不安全接受为零。可解优先把自然文本正例暂缓从225降至200。复用把新增确认从170降至152，回收额外CPU的单次确认成本约为11.4–12.9毫秒。 [Confirmation scheduling / 確認順序の比較 / 确认调度对照](docs/G3.4-Confirmation-Reuse.md)

🟢 [Done] In 12 fixed worlds, action-scoped evidence versions preserve full-audit results and snapshots, reduce sparse single-action warm support reads by 82.7%, and reduce total CPU by 4.5–6.3%. Reuse solves 502/1,152 versus 443/1,152 with priority alone, with zero unsafe accepts. Natural-text budget holds fall from 39 to 19 while source grammar and vocabulary account for 280 holds. The sampled fees do not pay back the extra work versus priority alone. The uniform-price threshold is about 95–111 ms per confirmation. / 固定12 worldで操作別の根拠版管理は全照合と結果・保存が一致し、低頻度・波及1操作のwarm支持参照を82.7%、総CPUを4.5〜6.3%削減しました。再利用の正答は502/1,152件、優先のみは443/1,152件で、誤受理はゼロでした。自然文の確認枠切れは39件から19件に減り、原文文法・語彙による保留は280件でした。今回の単価分布では優先のみとの差額を回収できず、一律単価の分岐は約95〜111 ms／件でした。 / 在12个固定世界中，按动作管理证据版本的结果和保存内容与全量审查一致。低频且只影响一个动作时，热态支持读取减少82.7%，总CPU减少4.5–6.3%。复用正确502/1,152，仅优先确认正确443/1,152，无误接受。自然句确认预算暂缓由39降至19，另有280次因源文语法或词汇暂缓。给定单价分布下，相对仅优先确认未收回额外成本，统一单价门槛约95–111毫秒／次。 [Action evidence versions / 操作別の根拠版管理 / 按动作管理证据版本](docs/G3.4-Action-Evidence-Versions.md)

🟢 [Done] In six fixed worlds, on-demand proof checking after cold restore reduces receipt-binding support reads by 85.2% and total CPU by 7.9–12.0% versus rebuilding the full index. Complete decisions, proof revisions and persisted bytes match across both hash orders. / 固定6 worldで冷復元後に必要な確認根拠だけを照合し、全索引再構築に比べ支持参照85.2%減、保存・復元込みの総CPU7.9〜12.0%減を確認しました。2つのハッシュ順で完全結果・根拠の版・保存バイトが一致しました。 / 在六个固定世界中，冷恢复后按需校验确认证据，较全量索引重建减少85.2%的回执绑定支持读取和7.9%–12.0%的总CPU。两种哈希顺序下的完整判断、证据版本和持久字节一致。 [Results / 比較結果 / 对照结果](docs/G3.4-Cold-Confirmation-Evidence.md)

🟢 [Done] Across twelve fixed worlds, deferred Event and graph restoration with exact save-validation reuse reduces total CPU 18.2–19.8%. A record archive reduces the payload read by 20.3% and raises total CPU by 84.7–86.3% when building it for one cold reopen per save. Complete results, proof versions and native bytes agree. / 固定12 worldでEvent・グラフの遅延復元と保存検証の再利用を組み合わせると、総CPUが18.2〜19.8%減りました。保存1回につき冷復元1回の条件では、根拠アーカイブの読出し量は20.3%減り、作成込みの総CPUは84.7〜86.3%増えました。完全結果・根拠版・ネイティブ保存バイトは一致しました。 / 在十二个固定世界中，延迟恢复 Event 和图并复用精确保存验证，使总 CPU 降低18.2%–19.8%。每次保存后冷恢复一次时，记录归档减少20.3%的读取载荷，含构建的总 CPU 增加84.7%–86.3%。完整结果、证据版本和原生字节一致。 [Results / 比較結果 / 对照结果](docs/G3.4-Checkpoint-Evidence.md)

🟢 [Done] Across eight fixed worlds, exact lookup of distant episode evidence reduces total CPU by 34.1–36.8% with a 512-read cap. Complete results, proof revisions and saved bytes agree across corrections and cold restores. With a 16-read cap, it completes 6,912 queries that the existing search withholds. All arms have zero false accepts. / 固定8 worldで、遠方のepisode内根拠を直接参照し、照合上限512件で総CPUを34.1〜36.8%削減しました。訂正と冷復元を含め、完全結果・根拠版・保存バイトは一致しました。上限16件では、現行検索が保留した6,912件の判断を完了しました。全方式で誤受理ゼロです。 / 在八个固定世界中，512条核对上限下远端回合证据直查使总CPU下降34.1%–36.8%。更正和冷恢复时的完整结果、证据版本与保存字节一致。16条上限下完成了现有搜索暂缓的6,912条查询。各组误接受为零。 [Results / 比較結果 / 对照结果](docs/G3.4-Distant-Episode-Evidence.md)

🟢 [Done] In 12 new independent worlds, fixed-state Primitive search reuse during long-plan trials cuts total CPU by 9.5–18.0% for resource chains and 7.1–12.8% for relational joins. Adoption decisions, proofs and snapshots agree. Candidate value against the factorized table remains below the registered cost criterion. / 新しい独立12 worldで、長い計画の試行間に同一状態のPrimitive探索を再利用し、総CPUを資源連鎖で9.5〜18.0%、関係結合で7.1〜12.8%削減しました。採用判断・根拠・保存復元は一致しました。差分因子化表に対する候補価値の費用基準は未達です。 / 在12个新的独立世界中，长计划试验间复用同状态的原语搜索，总CPU在资源链下降9.5%–18.0%，在关系合取下降7.1%–12.8%。采纳决定、证据与快照一致。相对增量因子表的候选收益仍未达到预注册成本门槛。 [Results / 比較結果 / 对照结果](docs/G3.4-Validation-Search-Reuse.md)

🟢 [Done] In twelve new worlds, reusing exact verification decisions across learning checkpoints reduces total CPU by 24.8–33.0% on resource chains and 17.9–20.7% on relational joins. Full and partial verification agree through shared corrections and equal-count support replacement. The factorized table solves 288/288 per family versus 240/288 for either candidate arm, and the G3.4 quality and cost gate remains unmet. / 新規12 worldで学習段階をまたいだ採用判断の再利用により、総CPUを資源連鎖で24.8〜33.0%、関係結合で17.9〜20.7%削減しました。共有訂正・同件数の支持差し替えを含め、全検証と部分再検証は一致しました。各課題族で差分因子化表は288/288、候補ありの両方式は240/288件で、G3.4の品質・費用基準は未達です。 / 在12个新世界中跨学习检查点复用完全一致的采纳决定，总CPU在资源链下降24.8%–33.0%，在关系合取下降17.9%–20.7%。含共享更正与等量支持替换时，全量和局部验证一致。各任务族增量因子表解出288/288，两种候选方案均为240/288，G3.4质量及成本门槛仍未达到。 [Results / 比較結果 / 对照结果](docs/G3.4-Candidate-Checkpoint-Reuse.md)

🟢 [Done] In two task families with 36 paired worlds, versioned contrast observations recovered 48 positives lost to incidental prerequisites. Final correct plans rose from 528/624 to 576/624, matching the incremental factorized table, with zero false accepts. The 144 indistinguishable requests were explicitly held. Complete results, proof versions and persisted bytes matched after cold restore. Total CPU was 24.8–43.5% above the table, leaving the G3.4 cost threshold unmet. / 2課題族の対応する36 worldで、版付き対照観測により、付随観測を前提にして失った正例48件が回復しました。最終正答は528/624件から576/624件に増え、差分因子化表と同数で、誤受理はゼロでした。識別不能な144件は明示的に保留しました。冷復元後も完全結果・根拠版・保存バイトは一致しました。総CPUは表より24.8〜43.5%多く、G3.4の費用基準は未達です。 / 在两个任务族的36个配对世界中，带版本的对照观测恢复了因附带前提丢失的48个正例。最终正确计划从528/624增至576/624，与增量因子表持平，误接受为零。明确暂缓144个无法区分的请求。冷恢复后完整结果、证据版本和保存字节一致。总CPU较因子表高24.8%–43.5%，G3.4成本门槛仍未达到。 [Results / 比較結果 / 对照结果](docs/G3.4-Incidental-Prerequisites.md)

🟢 [Done] In 12 fixed worlds with competing prerequisites, guided edits solve 208/240 held-out positives, compared with 160/240 for random proposals and 144/240 for keeping the conjunction. The equally informed incremental factorized table solves 224/240 at lower total cost. Guided candidates pass neither the G3.4 quality nor cost threshold. Applying the guided correction to a different transition law produces 32 false accepts. / 前提候補が競合する固定12 worldで、対照観測による訂正は留出正例208/240件、無作為な提案は160/240件、規則を維持する方式は144/240件でした。同じ根拠を使う差分因子化表は224/240件をより低い総費用で解きました。候補ありの方式はG3.4の品質・費用基準ともに未達で、異なる遷移規則への移植では32件を誤受理しました。 / 在前提竞争的12个固定世界中，对照观测指导的更正解出208/240个留出正例，随机提案160/240，保留原规则144/240。使用相同证据的增量因子表以更低总成本解出224/240。启用候选的方案未达到G3.4质量和成本门槛，迁移至不同转移规律时出现32次误接受。 [Results / 比較結果 / 对照结果](docs/G3.4-Prerequisite-Selection.md)

🟢 [Done] In a 12-case shared-resource replay pilot, producer progress scoped to each resource component cuts simulated mean wait from 14 to 3–5 ticks under sparse dependencies. Full replay agrees on confirmed states, evidence and revisions. The serial pilot shows no consistent CPU savings. / 共有資源再生の固定12条件で、依存先ごとの進捗通知により、依存が疎な場合のシミュレーション上の平均待ちが14から3〜5時刻に短縮しました。確定状態・根拠・版は全再生と一致し、逐次実験でのCPU削減は一貫しませんでした。 / 在共享资源重放的12种固定条件下，按依赖分量发布进度，使依赖稀疏时的平均模拟等待从14降至3–5个时刻。确认状态、证据和版本与全量重放一致，串行实验中的CPU降幅不稳定。 [Results / 比較結果 / 对照结果](docs/G3.4-Replay-Progress.md)

🟢 [Done] In 18 fixed worlds, selecting observations by disagreement between learned predictions verifies delayed corrections at tick 3 instead of 5. In the delayed profile false accepts fall from 24 when waiting and 12 in fixed order to zero. All arms have zero false withdrawals. Guided review temporarily holds 18 valid queries under noise. Results and proof versions match after cold restore. / 固定18 worldで、学習済み予測の食い違いから観測を選び、遅延反例時の訂正確定を時点5から3に早めました。誤受理は反例待ち24件・固定順12件からゼロになりました。全方式の誤撤回はゼロで、予測差方式は誤報条件で正例18件を一時保留しました。冷復元後の結果と根拠版は一致しました。 / 在固定18个世界中，按已学习预测的分歧选择观测，将延迟反例的更正确认由时点5提前至3。误接受从等待24次、固定12次降为零。各方案错误撤回均为零，噪声条件下分歧方案暂缓18个有效查询。冷恢复后结果和证据版本一致。 [Results / 比較結果 / 对照结果](docs/G3.4-Active-Refutation.md)

[Early transfer / 初期転移 / 早期迁移](docs/G3.4-Early-Transfer-2026-12-06.md) · [Primitive validation / 遷移検証 / 转换验证](docs/G3.4-Primitive-Signal-2026-12-08.md) · [Balanced transfer / 均等提示での転移 / 均衡迁移](docs/G3.4-Balanced-Transfer-2026-12-05.md) · [ROADMAP / ロードマップ / 路线图](docs/ROADMAP.md)

## How RISA works

1. **Events and graph.** A structured `Event` records actors, actions, targets, context, observed effects, relations and optional before-state information. Ingestion adds evidence-bearing nodes and edges to the graph.
2. **Learning and structural reuse.** RISA learns outcome counts, shared patterns, transition Primitives, role signatures, applicability conditions and unnamed concept candidates from repeated evidence. Candidate promotion uses disjoint development and final evidence.
3. **Prediction and adaptation.** Predictions return effects, scores, evidence IDs and structural paths. Pre-update validation, bounded Replay and change hypotheses can update the model. Context splitting, candidate merging and dormancy exist, but their causal value under drift is still unproven.
4. **Planning.** Forecasting, branch simulation, goal evaluation and counterfactual planning use the learned model. The planner supports state and numeric constraints, AND/OR goal decomposition, partial-order execution and threat diagnostics. Planning quality must be evaluated separately from world-model quality.
5. **Persistence.** The state uses schema v6, which persists the optional candidate role-refinement policy and target-role readout depth and migrates older states with the depth-one default. Rebuildable readout indexes are derived from Events on load; compact graph and candidate records preserve the evidence and evaluation state needed for reconstruction.

RISA currently accepts **structured JSON events**. Natural language, image and audio perception are outside this core. Planned neural, SNN, logic-gate and hardware paths are conditional on evidence that structural learning itself works.

## Repository layout

| Path               | Purpose                                                                      |
| ------------------ | ---------------------------------------------------------------------------- |
| `risa/core/`       | Event, graph, candidate and state models                                     |
| `risa/engine/`     | Ingestion, learning, discovery, prediction, Replay, planning and persistence |
| `risa/evaluation/` | Benchmark models and G3.2 measurement helpers                                |
| `risa/cli/`        | Command-line interface                                                       |
| `experiments/`     | Versioned manifests and reproducible experiment runners                      |
| `docs/`            | Roadmap, protocols, reports and machine-readable results                     |
| `data/`            | Small structured-world examples                                              |
| `tests/`           | Regression tests                                                             |

## Quick start

**English** · Requires Python 3.10 or newer. Run the commands below from the repository root.

**日本語** · Python 3.10以上が必要です。リポジトリのルートで以下のコマンドを実行します。

**简体中文** · 需要Python 3.10或更高版本。请在仓库根目录运行以下命令。

```bash
python3 -m risa.cli.main train data/toy_world.json --state-dir /tmp/risa-toy
python3 -m risa.cli.main predict --actor wolf --action run --state-dir /tmp/risa-toy
python3 -m pytest -q
```

The `wolf run` example is a smoke check: action frequency can produce the same answer. It does not establish structural generalization.

To inspect stateful branches and constraints:

```bash
python3 -m risa.cli.main train data/branching_world.json --state-dir /tmp/risa-branch
python3 -m risa.cli.main simulate --start-action route \
  --start-variable energy=5 --max-steps 2 --max-branches 4 \
  --state-dir /tmp/risa-branch
python3 -m risa.cli.main evaluate --start-action route \
  --require-state safe_path --forbid-state fast_path \
  --start-variable energy=5 --max-steps 2 \
  --state-dir /tmp/risa-branch
```

The CLI also provides `inspect`, `forecast`, `compose` and `plan`. Run `python3 -m risa.cli.main --help` or a subcommand's `--help` for options. Examples for conjunction, disjunction and nested AND/OR plans are in `data/`.

## Reproduce the research checks

```bash
python3 -m experiments.comparative_evaluation \
  --manifest experiments/g1_manifest.json --output /tmp/g1-results.json
python3 -m experiments.scale_evaluation \
  --manifest experiments/g3_scale_manifest.json --output /tmp/g3-scale-results.json
python3 -m experiments.g3_drift_preflight \
  --manifest experiments/g3_drift_preflight_manifest.json \
  --output /tmp/g3-drift-preflight-results.json
python3 -m experiments.g3_lifecycle_readiness \
  --manifest experiments/g3_lifecycle_readiness_manifest.json \
  --output /tmp/g3-lifecycle-readiness-results.json
python3 -m experiments.g3_drift_candidate_primed \
  --manifest experiments/g3_drift_candidate_primed_manifest.json \
  --output /tmp/g3-drift-candidate-primed-results.json
```

The G3.2 preflights are **development diagnostics**. Their expected opportunity-gate result is `fail`; neither substitutes for an independent final experiment. The lifecycle pilot shows that validated specialized parents can become dormant after a validated merge. The candidate-primed drift preflight shows that this validation disappears during B observations. Postphase re-adoption needs new labels, and dynamic rediscovery needs more A2 Events. None of these diagnostics demonstrates a drift benefit. G3.1's 100k full-scan reference can take substantially longer than the other checks. The committed result artifacts and their manifests are linked from the corresponding reports.

To profile the actual training-to-persistence path with fixed per-scale budgets:

```bash
python3 -m experiments.end_to_end_scale_evaluation \
  --manifest experiments/g3_end_to_end_manifest.json \
  --output /tmp/g3-end-to-end-results.json
```

A time-limited scale reports `scale_gate_incomplete`, with the last completed chunk and process wall time. It does not count as a completed large-scale run.

State files use compact JSON by default. The schema and values are unchanged; Python callers can use `save_state(state, path, pretty=True)` for the previous readable formatting. Measured save work and output size are lower; see the [optimization report](docs/Software-Optimization-2026-10-07.md) for before/after results and limitations.

## Roadmap

- 🟢 [Done] G0–G2.6: structured-event semantics, targeted comparisons, candidate lifecycle, induced roles and persistence checks.
- 🟢 [Done] G3.1: indexed prediction access and bounded Replay selection measured through 100k synthetic events.
- 🟢 [Done] G3.2 groundwork: mechanism switches, drift metrics, online runner, probe-backed candidate adoption, and separate pilots that exercise split and merge/dormancy switches. The combined drift fixture still lacks these opportunities.
- 🟢 [Done] G3.2: closed the drift-development cycle as a documented negative result; the independent final set remains unused.
- 🟢 [Done] G3.3 profiling runner: real training stages, bounded subprocesses, planning, compaction and save/load checks; chronological change detection now avoids full-history sorting. [Protocol](docs/G3.3-End-to-End-Protocol.md).
- 🟢 [Done] G3.3 [Capacity evidence / 容量の測定結果 / 容量证据](#g33-capacity)
- 🔴 [Later] Check stability under varied loads and review persistence costs before 1M. / 負荷を変えた安定性と保存復元費用を確認してから100万件を検討します。 / 在扩大到百万条前，核验不同负载下的稳定性及持久化成本。
- 🟢 [Done] G3.4 [Independent growth curves / 独立worldの成長曲線 / 独立世界增长曲线](docs/G3.4-Independent-Growth-2026-12-05.md) · [Balanced transfer / 均等提示の転移 / 均衡迁移](docs/G3.4-Balanced-Transfer-2026-12-05.md)
- 🟢 [Done] G3.4 [Discover longer plans from training episodes / 訓練エピソードから長い計画を発見 / 从训练片段发现长计划](docs/G3.4-Discovered-Plans-2026-12-12.md)
- 🟢 [Done] G3.4 [Competing signatures and adoption cost / 競合署名と採用費用 / 竞争签名与采纳成本](docs/G3.4-Competing-Signatures-2026-12-12.md)
- 🟢 [Done] G3.4 [Independent candidate comparison / 候補構造の独立比較 / 候选结构独立对照](docs/G3.4-Candidate-Value-Results.md)
- 🟠 [Next] G3.4 [Audit verification and shared evidence costs / 採用検証と根拠共有の費用 / 核查采纳验证与证据共享成本](docs/ROADMAP.md)
- 🔴 [Later] G4: test second-generation concepts, self-formed hierarchy and transfer to a new small world using lineage-disjoint held-out evidence.

The long-term test is whether more experience produces more reusable structure, lower marginal storage and search cost, and higher success on unseen problems **at the same time**. If structure counts and costs grow roughly with the event log while only accuracy improves, the condensation hypothesis needs revision. The [roadmap](docs/ROADMAP.md) defines the evidence gates and later research options.

## Documentation

- [Roadmap](docs/ROADMAP.md)
- [G3.2 drift protocol](docs/G3.2-Drift-Protocol.md) and [preflight report](docs/G3.2-Drift-Preflight-2026-09-16.md)
- [G3.1 scale report](docs/G3-Scale-Evaluation-2026-09-13.md)
- [G2 structural reuse](docs/G2-Structural-Reuse-Evaluation-2026-09-08.md), [derived candidates](docs/G2-Derived-Candidate-Evaluation-2026-09-11.md), [context conjunctions](docs/G2-Context-Conjunction-Evaluation-2026-09-12.md), [persistence](docs/G2-Persistence-Evaluation-2026-09-10.md)
- [G1 comparative evaluation](docs/G1-Comparative-Evaluation-2026-09-08.md)
- [MVP technical design](docs/RISA-MVP-1-Technical-Design.md) and [concept condensation notes](docs/RISA-Undivided-Knowledge-and-Concept-Condensation.md)

## Research updates / 研究の更新 / 研究更新

Event persistence now filters omitted defaults before recursive copying while preserving saved bytes. 日本語: Event保存時の不要な既定値コピーを削減し、保存バイト列を維持します。简体中文: Event保存前排除无需保存的默认字段，保持保存字节不变。[Measured results / 計測結果 / 测量结果](docs/Event-Export-Optimization-2026-10-07.md).

Prediction index rebuilding now bounds duplicate-list scans for large effect buckets and reuses per-Event role/key work. 日本語: 大きな効果バケットの重複確認とEventごとの役割・キー再計算を削減します。简体中文: 减少大型效果桶的重复检查及每Event角色与键的重复计算。[Results and measured tradeoffs / 結果と交換条件 / 结果与实测成本](docs/Index-Reconstruction-Optimization-2026-10-07.md).

Graph restoration shares repeated immutable context tuples with a bounded temporary pool. 日本語: Graph復元で不変context tupleを共有し、保持メモリと読み込み・保存時間を削減します。简体中文: Graph恢复使用有上限的临时池共享不可变context元组，减少保留内存及加载、保存时间。[Measurements, cache audit and limitations / 計測・cache監査・制限 / 测量、缓存审计及限制](docs/Graph-Restoration-Optimization-2026-10-07.md).

Clean Replay now shares the effects-only prediction path and avoids unused provenance construction. 日本語: Replayの正誤判定では不要な出典生成を省き、公開予測の出典は維持します。简体中文: Replay正误判断省略未使用的来源生成，公开预测仍保留来源。[Measurements and Pending conditions / 計測と保留条件 / 测量及暂缓条件](docs/Replay-Optimization-2026-10-08.md).

学習履歴の選択処理を最適化しました。測定結果と単一episodeでの負荷増は[評価報告](docs/History-Setup-Optimization-2026-10-08.md)に記載しています。

English: Training history selection now avoids unused sorting/grouping; the report includes measured gains and the single-episode cost.

简体中文: 学习历史选择减少无用排序与分组；报告记录收益及单episode开销。

入力検証の履歴コピー・集計を削減しました。[評価報告](docs/Input-Validation-Optimization-2026-10-09.md)には互換性検証、小規模の負荷増、全経路timeoutも記録しています。

English: Input validation reduces history copying/grouping; the report records compatibility, small-case overhead and the remaining full-path timeout.

简体中文: 输入验证减少历史复制与分组；报告记录兼容性、小规模开销及仍存在的完整流程超时。

通常Eventの保存コピーを軽量化しました。[評価報告](docs/Event-Flat-Export-Optimization-2026-10-09.md)に保存速度、完全互換性、全経路の単発結果を記載しています。

English: Flat Event export uses lightweight copying; the report covers saving performance, exact compatibility and the single full-path result.

简体中文: 普通Event保存使用轻量复制；报告记录保存性能、完整兼容性及单次完整流程结果。

G3.4の成長・未知entity転移pilotを追加しました。精度は飽和し保存量の増分はほぼ線形でした。[評価報告](docs/G3.4-Growth-Pilot-2026-10-09.md)。

English: The G3.4 growth/novel-entity pilot shows saturated accuracy and approximately linear marginal storage; the joint growth hypothesis is not supported in this fixture.

简体中文: G3.4增长及未知entity迁移pilot显示精度饱和、边际存储近似线性；该负载不支持联合增长假设。

系列・誘導roleのG3.4b pilotで発見した合成の対象役割接地を修正し、誤受理は0になりました。凝縮効果は未実証です。[評価報告](docs/G3.4-Structural-Growth-2026-10-09.md)。

English: The G3.4b target-role grounding repair eliminates unsupported/reversed-relation false accepts; condensation remains unproven.

简体中文: G3.4b目标角色接地修复消除非支持及反向relation的误受理，凝聚效果仍未证明。

[Composition grounding regression / 合成接地の修正回帰 / 合成接地修复回归](docs/G3.4-Composition-Grounding-2026-10-09.md).

Ordinary actor/target composition now enforces joint typed evidence and identity equality: both ordinary and candidate paths score100% in the five-seed regression, eliminating the previous candidate gain. This remains a repair regression, not independent condensation evidence. [Actor binding report / actor束縛修正 / actor绑定修复](docs/G3.4-Actor-Binding-2026-10-09.md).

日本語: 通常合成にもactor/target役割とidentity等値の共同照合を追加。5 seed回帰で両経路100%となり、旧候補利得は消失した。独立した凝縮効果の証拠ではない。

简体中文: 普通合成新增actor/target角色与identity等值的joint验证，五seed回归两路径100%，旧候选增益消失；不属于独立凝聚效果证据。

The new joint-binding entity fixture ties a learned grounded contract table with simple search at100% quality. Proposed candidates remain unadopted and storage grows nearly linearly; this does not establish condensation or an independent-final world result. [Quality report / joint品質報告 / joint质量报告](docs/G3.4-Independent-Joint-Quality-2026-10-10.md).

日本語: 新しいjoint束縛entity課題は学習済み具体表と同率100%。候補未採用・保存量ほぼ線形で凝縮は未実証。

简体中文: 新joint绑定entity任务与学得具体表同为100%；候选未采纳、存储近线性，凝聚未获证明。

Direct composition counters show constant search nodes but grounding Event accesses rising288→576→1,152 for8→16→32 Events, with exact instrumented/uninstrumented results. [Search-work report / 合成仕事量 / 合成工作量](docs/G3.4-Composition-Search-Work-2026-10-10.md).

日本語: 合成node数は一定でも役割接地のEvent参照は経験数に比例して増える。query仕事量低下は未実証。

简体中文: 合成node数固定，但角色接地Event访问随经验线性增加，query工作量降低未获证明。

G3.4 now includes unseen complete paths and dependency counterexamples inspired by Memory Mosaics.
Native RISA and a guarded factorized table both score360/360; candidate adoption remains zero and evidence
reads grow linearly. This validates supplied-contract composition, not candidate superiority or condensation.
[Protocol / 実験契約 / 实验协议](docs/G3.4-Compositional-Holdout-Protocol.md) ·
[Results / 結果 / 结果](docs/G3.4-Compositional-Holdout-2026-10-10.md).

日本語: G3.4へ未知全経路と独立化してはいけない反例を追加。RISAと制約保持の因子化表は各360/360、候補採用0。
証拠参照は線形増加し、候補優位・凝縮は未実証。既知の明示制約を守った合成の開発評価である。

简体中文: G3.4新增未知完整路径及不可独立化反例。RISA与保留约束的因子化表均360/360、候选采纳零。
证据读取线性增长，候选优势与凝聚未获证明；这是已知明确约束下的组合开发评估。

### Opt-in Primitive grounding index

A reconstructible joint-role/identity summary preserves complete full-scan results across incremental learning and reloads (1,200/1,200 correct). At512 Events, 80 warm queries use zero grounding Event reads after512 build reads, versus36,864 full-scan reads. This does not reduce persisted Event storage or establish structural quality superiority. [Report](docs/G3.4-Primitive-Grounding-Index-2026-10-10.md).

日本語: opt-in接地indexは完全結果を保持し、512 Eventで構築512参照後、80 queryの接地参照36,864→0。保存量削減・品質優位は未実証。

简体中文: opt-in接地index保持完整结果；512 Event构建512访问后，80 query接地访问36,864→0。尚未证明存储降低或质量优势。

The compositional G3.4 fixture also preserves all720 complete results, including unseen paths and dependency
counterexamples. Warm grounding reads drop to zero; full rebuilds still read24/48/96 Events. Paired build,
append, query, fresh-file save/load and allocation measurements retain a96-Event save-time regression.
Persisted bytes are identical. [Cost audit / 費用監査 / 成本审计](docs/G3.4-Compositional-Grounding-Costs-2026-10-10.md).

日本語: 未知組合せ・依存反例720 queryも完全一致。warm参照0、全再構築は24/48/96 Eventを参照。
構築・更新・保存/復元費用を測定し、保存バイト列は同一。96 Eventの保存時間悪化も保持している。

简体中文: 未知组合及依赖反例720 query完整一致，warm访问零，全重建仍读取24/48/96 Event。
已测构建、更新、保存/恢复成本，持久化字节相同，并保留96 Event保存时间变慢的结果。

The96-Event save regression reproduces with GC pauses concentrated in the indexed arm; balanced save order
removes the consistent35% gap. The benchmark now uses four repetitions. Interleaving preserves32,472 complete
results, but cold rebuilds lose at one query per update and improve at40 in this fixture.
[Follow-up / 追試 / 后续](docs/G3.4-Save-GC-and-Interleaving-2026-10-10.md).

日本語: 保存悪化をGC停止の偏りへ切り分け、測定順を均等化。交互実行32,472 queryは完全一致。
更新ごとに1 queryでは全再構築が不利、40 queryでは短縮。保存の本番動作は変更しない。

简体中文: 保存恶化主要对应GC停止偏斜，已均衡测量顺序。交替执行32,472 query完整一致，
每更新单query全重建不利、40 query改善；生产保存行为不变。

Incremental grounding maintenance is now opt-in with `build_primitive_grounding(state, incremental=True)`.
At96 Events it reduces append-maintenance reads from4,578 to96 for single-Event updates, preserving97,416
complete query comparisons and saved bytes. Total-time gains depend on query density; scan/rebuild remain
available. [Results / 結果 / 结果](docs/G3.4-Incremental-Grounding-2026-10-11.md).

日本語: 接地indexのappend差分更新を追加。97,416完全結果比較と保存内容を維持し、1 Event更新時の維持参照4,578→96。
合計時間は常に改善するわけではなく、明示opt-inを維持する。

简体中文: 新增接地index的append差分维护，保持97,416完整结果及保存内容，单Event更新维护读取4,578→96。
总时间并非始终改善，保持显式opt-in。

役割・witnessの多様化評価では72軌跡の完全結果・実保存を照合し、appendの全集合コピーと並べ直しを除去しました。方式選択の費用条件と悪化例も[計測報告](docs/G3.4-Grounding-Diversity-2026-10-11.md)に記録しています。

The diversity study verifies complete results and saved bytes across72 trajectories, removes full-set append copying/sorting, and records selection costs and regressions in the linked report.

角色与witness多样性实验验证72条轨迹的完整结果与保存字节，移除追加的全集合复制/排序，并记录选择成本和退化情况。

同じactor役割に集中するwitness向けに、役割対とidentityを保持した[接地検索索引](docs/G3.4-Grounding-Lookup-2026-10-11.md)を追加しました。256種類では旧線形index比でquery時間を59〜68%削減し、構築・更新・メモリ増加も計測しました。

A joint role/identity lookup reduces queries against concentrated witnesses by59–68% at256 types versus the prior linear index; the linked report records build/update and memory costs.

新增保留角色对与identity的接地查询索引，256种集中witness的query时间较旧线性index减少59–68%，报告包含构建、更新及内存成本。

[接地lookupの辞書予算](docs/G3.4-Grounding-Budget-2026-10-12.md)を明示指定できるようにしました。Primitive単位で超過すると、完全結果を保つ線形検索へ戻ります。状態全体やRSSの上限ではありません。

An explicit per-primitive grounding lookup-container budget now falls back to exact linear scans on overflow. It is not a total-state or RSS limit.

新增显式的每Primitive接地lookup字典预算，超限后精确线性扫描，不是整个状态或RSS上限。

[全Primitive合計のlookup予算](docs/G3.4-Grounding-Total-Budget-2026-10-12.md)を追加しました。lookupと線形検索の混在を12個の別process・3 hash seedで検証し、完全結果と保存内容の一致、構築・更新・検索・メモリ費用を確認しています。

Aggregate lookup-container budgets now support mixed lookup/linear execution, verified across12 fresh processes and3 hash seeds with exact results/persistence and measured build/update/query/memory costs.

新增所有Primitive的lookup容器总预算，支持lookup/线性混合；在12个独立process及3个hash seed验证完整结果、保存一致性及构建/更新/查询/内存成本。

[query頻度によるlookup再配置](docs/G3.4-Grounding-Frequency-2026-10-12.md)を明示的に有効化できます。直近の接地参照回数と辞書サイズで割当・再昇格し、同じ予算のID順方式と再配置費用込みで比較しています。

Opt-in query-frequency lookup allocation promotes entries using recent grounding accesses per dictionary byte, compared with equal-budget ID order including reallocation costs.

可显式启用query频率lookup分配，以最近接地访问/字典bytes升级，与同预算ID顺序比较并计入重分配成本。

[再配置の安定化](docs/G3.4-Grounding-Stability-2026-10-15.md): `rebalance_primitive_grounding(state, confirmation_windows=2)`で同じ割当案を2区間確認し、`minimum_residency_windows=2`で移動後の最低保持区間を指定できます。既定の即時頻度方式とID順を含む4方式を、3種類のquery密度で比較しています。

[Stable allocation](docs/G3.4-Grounding-Stability-2026-10-15.md): opt into two-window confirmation or minimum residency at each rebalance call. Four equal-budget modes are compared across three query densities; defaults remain unchanged.

[稳定分配](docs/G3.4-Grounding-Stability-2026-10-15.md)：可在每次重分配时指定连续两个区间确认或最短保持区间。以三种query密度比较四种同预算方式，默认保持不变。

[冷候補調査と費用回収](docs/G3.4-Grounding-Payback-2026-10-15.md): 頻度再配置は、区間内で未参照の費用未調査候補を保留し、後で参照されたときに調査します。開発用の独立・結合worldで実composerの接地参照分布と再配置込みの費用回収を測定します。実運用ログの検証は未完了です。

[Cold probes and payback](docs/G3.4-Grounding-Payback-2026-10-15.md): defer unknown-cost unaccessed candidates until queried. Evaluate actual composer accesses and amortization on development worlds; production-trace validation remains open.

[冷候选探测与成本回收](docs/G3.4-Grounding-Payback-2026-10-15.md)：未访问且成本未知的候选延后至访问时探测。在开发world测量实际composer访问及成本回收，生产日志验证仍未完成。

[検索利益による配分](docs/G3.4-Grounding-Benefit-2026-10-22.md): 過去の照合例で線形/lookup単価を明示計測し、`allocation_metric='benefit'`で計測・昇格費用を考慮できます。計測費用込みの比較では頻度方式より遅かったため、実験用opt-inに限定しています。既定は従来どおりです。

[Measured-benefit allocation](docs/G3.4-Grounding-Benefit-2026-10-22.md): explicitly calibrate past binding samples and opt into `allocation_metric='benefit'`. Including profiling/setup costs, this lost to frequency ranking in the tested conditions; it remains experimental and opt-in.

[实测收益分配](docs/G3.4-Grounding-Benefit-2026-10-22.md)：显式计测历史照合样本，通过`allocation_metric='benefit'`考虑计测/升级费用。计入这些成本后在测试条件慢于频率方式，仅实验性启用，默认不变。


[計測値の再利用](docs/G3.4-Grounding-Reuse-2026-10-22.md): 同じjoint witnessと照合例の計測を`reuse=True, max_reuses=2`で再利用できます。変化時と再利用上限で再計測します。実験用の利益配分に対する明示オプションです。

[Calibration reuse](docs/G3.4-Grounding-Reuse-2026-10-22.md): opt into bounded reuse for unchanged joint witnesses and binding samples, refreshing on changes or the reuse limit. Benefit allocation remains experimental.

[计测值复用](docs/G3.4-Grounding-Reuse-2026-10-22.md)：相同joint witness及照合样本可显式限次复用，变化或达到上限时重测。收益分配仍为实验功能。


[区間全体からの標本化](docs/G3.4-Grounding-Sampling-2026-10-22.md): `GroundingSampleWindow`で過去のjoint照合を一定数保持し、calibrationへ渡せます。reservoir方式は先頭以外も選びますが、追加費用と有限標本による見落としがあるため明示オプションです。

[Whole-window samples](docs/G3.4-Grounding-Sampling-2026-10-22.md): explicitly collect bounded joint bindings with `GroundingSampleWindow` for calibration. Reservoir sampling covers beyond the prefix, with additional cost and possible missed drift.

[全区间采样](docs/G3.4-Grounding-Sampling-2026-10-22.md)：使用`GroundingSampleWindow`显式收集限量联合照合供计测。reservoir可选取前缀之外的样本，但有额外成本和遗漏变化的可能。

[収集間隔の制御](docs/G3.4-Grounding-Cadence-2026-10-26.md): `GroundingSampleSchedule`で収集する区間を明示的に選べます。省略区間はフック不要、既知の変更時は強制収集可能です。省略中の分布変化は検出できないため、既定は毎区間です。

[Collection cadence](docs/G3.4-Grounding-Cadence-2026-10-26.md): `GroundingSampleSchedule` explicitly selects collection windows, with no observer on skipped windows and optional forced refresh. Skipped-window drift is unobserved; the default interval is one.

[采样间隔](docs/G3.4-Grounding-Cadence-2026-10-26.md)：`GroundingSampleSchedule`显式选择采样区间，跳过区间无需观察器，已知变化可强制采样。无法检测跳过区间的漂移，默认间隔为一。

[短期変化と件数ヒント](docs/G3.4-Grounding-Transient-2026-10-28.md): `GroundingCountTrigger`は完了区間の件数変化から次区間の強制収集を促します。比較可能な区間と既存の件数を使う明示オプションです。同件数の役割・identity変化や、既に終了した短期変化は検出できません。

[Transient drift and count hints](docs/G3.4-Grounding-Transient-2026-10-28.md): opt-in `GroundingCountTrigger` uses completed counts from comparable windows to request collection in the next window. It cannot detect equal-count role/identity drift or recover a transient that has ended.

[短期漂移与计数提示](docs/G3.4-Grounding-Transient-2026-10-28.md)：显式`GroundingCountTrigger`使用可比窗口的完成计数，提示下一窗口强制采样。无法检测同计数角色/identity漂移，也无法恢复已结束的短期变化。

[長い照合列の収集費用 / Sampling long binding streams / 长照合流采样](docs/G3.4-Grounding-Skip-2026-11-02.md): `policy='skip'` は標本の次の入れ替え位置を先に決めます。長い列向けの明示オプションです。 / Use skip sampling explicitly for long per-Primitive streams; the default stays unchanged. / 长流可显式选用跳过采样，默认方式不变。


[Collector memory budget / 収集メモリ予算 / 采样内存预算](docs/G3.4-Grounding-Collector-Budget-2026-11-19.md): RNGの遅延生成で多数短列の保持量を60.3%削減。総byte上限は実験用opt-inで、停止後の標本欠落と計量費用が残ります。 / Lazy RNG reduces many-short-stream retained memory by 60.3%; aggregate byte caps remain experimental due to coverage loss and accounting cost. / 延迟RNG使大量短流保留内存减少60.3%；总字节上限仍为实验选项，存在覆盖损失和计量成本。

[Conservative collector accounting / 保守的な差分計量 / 保守增量计量](docs/G3.4-Grounding-Collector-Accounting-2026-11-19.md): 予算に余裕がある更新では全量走査と試行コピーを省略し、同じ標本と停止位置を維持します。 / Skip full accounting and trial copies when conservative headroom permits, preserving samples and stopping. / 保守余量足够时省略全量计量及试验复制，保持样本和停止位置。

[Late-query collection / 後半queryの収集 / 后段query采集](docs/G3.4-Grounding-Recent-2026-11-19.md): `policy='recent'`で同じbyte予算内の最近のjoint bindingを収集できます。分布変化への追従は改善しますが、全区間の代表性と総費用にトレードオフがあり、明示opt-inです。 / Recent sampling stays within the byte cap and follows shifts, with full-window quality and cost tradeoffs; opt-in only. / 近期采样在字节预算内跟随分布变化，全窗口质量及总成本存在权衡，需显式启用。

[Recent accounting cost / recentの計量費用 / recent计量成本](docs/G3.4-Grounding-Recent-Cost-2026-11-19.md): 同じ標本・byte予算で重複計量を省略し、32KiB条件の総CPU比中央値0.801。4KiBではほぼ同率で、recentは明示opt-inを維持します。 / Guarded accounting preserves samples and budgets; 32KiB paired CPU median is 0.801, tight budgets are roughly unchanged. Recent remains opt-in. / 带保护的计量保持样本及预算，32KiB配对CPU中位比0.801，紧预算基本不变，recent仍显式启用。


[Grounding correction / 接地訂正 / 接地修改](docs/G3.4-Grounding-Correction-2026-11-24.md): `GroundingCorrectionTracker` は報告されたEvent変更の影響先だけを再構築する明示APIです。局所CPU比0.253–0.336、総費用の一貫した改善は未確認。学習状態全体の訂正は行いません。 / Explicit scoped cache refresh reduces local CPU to0.253–0.336 of full rebuilds; overall savings remain unproven. It does not repair learned-world state. / 显式局部缓存刷新CPU为全重建的0.253–0.336，整体收益尚未确认，不修正学习状态整体。

## License / ライセンス / 许可证

- **English** · RISA is released under the [MIT License](LICENSE). If you fork RISA for research, we hope you will work to make the research that grows from your fork useful to people and AI.
- **日本語** · RISAは[MITライセンス](LICENSE)で公開しています。研究のためにフォークされる方には、そこから生まれる研究が人とAIの役に立つよう努めていただけると幸いです。
- **简体中文** · RISA依据[MIT许可证](LICENSE)发布。如果您为研究而派生本项目，我们希望您努力让由此开展的研究造福人类，并对AI的发展有所帮助。

Third-party MASSIVE corpus excerpts follow CC BY 4.0. / 第三者のMASSIVEコーパス抜粋にはCC BY 4.0が適用されます。 / 第三方MASSIVE语料节选采用CC BY 4.0。 [Annotation audit / 注釈監査の出典 / 标注审计署名](docs/G3.4-Multilingual-Audit-Protocol.md) · [Scope audit / 適用範囲監査の出典 / 范围审计署名](docs/G3.4-Multilingual-Scope-Protocol.md) · [Coverage audit / 原文照合の出典 / 覆盖审计署名](docs/G3.4-Translation-Coverage-Protocol.md) · [Confirmation scheduling / 確認順序評価の出典 / 确认调度署名](docs/G3.4-Confirmation-Reuse-Protocol.md) · [Action evidence versions / 根拠版管理評価の出典 / 证据版本评估署名](docs/G3.4-Action-Evidence-Versions-Protocol.md)
