# G5 — Local rule ranking / 局所的な規則順位付け / 局部规则排序

[Fixed protocol / 固定条件 / 固定条件](../experiments/g5_local_rule_ranking_manifest.json) · [Runner / 実行コード / 运行代码](../experiments/local_rule_ranking_evaluation.py) · [Ranking policy / 順位付け実装 / 排序策略](../risa/evaluation/local_rule_ranking.py)

## Protocol / 実験条件 / 实验条件

**English.** The fixed manifest crosses six seeds, two one-step rule families, and four observation profiles to form 48 worlds. Each has six learned Primitives and two applicable rules per interval. Training Events, ranking observations, verification panels and final queries use disjoint entities and episodes. The four profiles hold A steady, shift A→B→A, repeat that shift with aliased reports and exact replays from one faulty origin, or return with observations for only one of the two relevant rules and one erroneous report. The two families use different state and resource effects. All arms receive the same streams and use the same planner. At budgets of 2, 4 and 6, each selected rule is offered seven independent verification observations. The planner can apply only rules that pass the current revision of the full panel.

**日本語。** 6 seed・1手の規則族2種・観測列4種を事前に固定し、48 worldを評価しました。各worldに学習済みPrimitiveが6件あり、各区間で2件が適用可能です。学習Event・順位付け用観測・採用検証・最終queryは個体とepisodeを分離しました。観測列はAの継続、A→B→A、同じ変化に単一の誤った由来から別IDの複製と同一再送が加わる場合、復帰時に関連規則2件のうち1件しか観測できず誤報も届く場合です。2規則族は状態・資源に対する効果が異なります。全方式に同じ列とplannerを与え、検証枠は2・4・6件で、選んだ規則ごとに独立した検証観測7件を使います。plannerは当該区間の新版で検証パネル全体を通過した規則だけを使用します。

**简体中文。** 清单预先固定六个种子、两类单步规则和四种观测序列，共48个世界。每个世界有六条已学原语，每个阶段允许两条规则。训练Event、排序观测、采纳验证及最终查询的实体和回合相互独立。四种序列分别为持续A、A→B→A、相同变化中混入同一错误来源的不同ID副本与原样重发，以及返回时只能观测两条相关规则中的一条且存在误报。两类规则的状态及资源效果不同。所有方案使用同样的序列与规划器。验证名额为2、4、6，每条选中规则使用七条独立验证观测。规划器只可应用通过当前版本完整面板的规则。

The current-order control uses the planner's Primitive score and stable ID tie-break across the shared pool. Support count adds raw positive deliveries to training support. Local ranking counts one signed vote per origin and rule in each interval, up to four origins. Opposing readings from the same origin cancel its vote. The bounded prior halves toward zero per elapsed interval. Ranking pairs differ by the connection condition and can report a failed attempt where the rule predicts success. / 現行順は候補集合をplannerのPrimitiveスコアで並べ、同点はIDで決めます。支持件数順は学習時の支持に正の配信件数を足します。局所順位付けは各区間で規則・由来ごとに符号付きの1票を数え、由来数は最大4件とします。同じ由来で判定が矛盾した票は相殺し、過去の得点は区間ごとにゼロへ向けて半減します。順位付けでは接続条件だけが異なる観測対を使い、規則が成功を予測した手での失敗も記録します。 / 现行顺序按规划器原语分数排序，同分按稳定ID决定。支持计数把收到的正例数加到训练支持量。局部排序对每阶段、每条规则及每个来源最多计一张有符号的票，来源最多四个。同源的相反报告抵消其票，有界历史分每阶段向零减半。排序观测对仅改变连接条件，也记录规则预测成功而实测失败的尝试。

## Quality / 正答と誤受理 / 正确率与误接受

| Profile / 条件 / 条件 | Current order / 現行順 / 现行顺序 | Support count / 支持件数順 / 支持计数 | Local ranking / 局所順位付け / 局部排序 |
| --- | ---: | ---: | ---: |
| Stable / 安定 / 稳定 | 24 / 24 / 24 | 42 / 72 / 72 | **72 / 72 / 72** |
| A→B→A | 24 / 18 / 24 | 42 / 42 / 60 | **72 / 72 / 72** |
| A→B→A with aliases / 同じ由来からの重複あり / 同源重复 | 24 / 18 / 24 | 30 / 36 / 36 | **72 / 72 / 72** |
| Sparse, noisy return / 復帰時に疎・誤報あり / 返回时稀疏且有误报 | 24 / 18 / 24 | 42 / 42 / **36** | 72 / 72 / 30 |
| Total / 合計 / 总计 | 270/864 | 552/864 | **822/864** |

At the two-rule budget, each profile has 72 valid queries per interval. All policies have 0/19,872 false accepts, including wrong role, same identity, missing conditions, inadequate resources and zero-step controls. With four slots, local ranking answers 864/864, supports answer 834/864 and current order answers 522/864. All three reach 864/864 with six slots. The sparse/noisy return limits the two-slot policy even though the full verification panels are available for candidates that make the cut. / 検証2枠では各条件の各区間に正例72件があり、全方式で負例19,872件の誤受理はゼロでした。負例には役割違い・同一個体・状態不足・資源不足・0手を含めました。4枠では局所順位付け864/864、支持件数834/864、現行順522/864件で、6枠では全方式が864/864件です。復帰時に観測が疎で誤報もある場合は、選ばれた規則を完全なパネルで検証しても、2枠では採用候補を十分に集められませんでした。 / 两个名额时每种条件每阶段有72个正例，所有方案在19,872个负例上均无误接受。负例含错误角色、相同身份、缺失状态、资源不足和零步。四个名额时局部排序为864/864、支持计数为834/864、现行顺序为522/864。六个名额时均为864/864。返回时的稀疏和误报使两个名额不足以覆盖需要的候选，即使入选规则使用完整面板验证。

## Cost and reproducibility / 費用と再現性 / 成本与可复现性

The two-slot comparison charges native training, ranking, verification, warm and cold queries, save and cold restore equally. Verification time includes publishing the selected panels. The diagnostic re-save used to compare bytes is outside the workload timing. Observation deliveries are reported as counts. Physical acquisition time is unmeasured. / 検証2枠の比較では、通常学習・順位付け・パネルの登録と検証・検索と冷復元後の再検索・保存復元を計上します。バイト列の照合用再保存は計測から分けました。観測の受け渡しは件数で記録し、実環境の収集時間は未測定です。 / 两个名额的对照计入常规学习、排序、验证面板的登记和验证、查询与冷恢复后的查询及保存恢复。用于比较字节的重存与工作负载计时分开。观测传递按条数记录，实际采集时间未测。

| Two slots, all worlds / 全world・2枠 / 全部世界、两个名额 | Total CPU / 総CPU / 总CPU (s) | Wall time / 実時間 / 实际用时 (s) | Verification CPU / 検証CPU / 验证CPU (s) | Median ranking record / 順位付け記録の中央値 / 排序记录中位数 (bytes) |
| --- | ---: | ---: | ---: | ---: |
| Current order / 現行順 / 现行顺序 | 9.63–10.09 | 15.18–19.59 | 0.200–0.206 | 26 |
| Support count / 支持件数順 / 支持计数 | 9.98–10.75 | 16.28–20.86 | 0.210–0.239 | 1,186 |
| Local ranking / 局所順位付け / 局部排序 | 10.65–11.32 | 17.27–20.35 | 0.227–0.251 | ≈1,942 |

| Aliased reports, 216/216 correct / 同じ由来の重複あり・216/216正答 / 同源重复且216/216正确 | Slots per interval / 区間あたり検証枠 / 每阶段名额 | Panels / 検証パネル / 验证面板 | Verification observations / 検証観測 / 验证观测 | Total CPU / 総CPU / 总CPU (s) | Wall time / 実時間 / 实际用时 (s) |
| --- | ---: | ---: | ---: | ---: | ---: |
| Current order / 現行順 / 现行顺序 | 6 | 216 | 1,512 | 2.85–3.13 | 4.31–6.10 |
| Support count / 支持件数順 / 支持计数 | 4 | 144 | 1,008 | 2.75–2.89 | 4.92–5.61 |
| Local ranking / 局所順位付け / 局部排序 | 2 | 72 | 504 | 2.67–2.83 | 3.83–5.85 |

Times show the range across the two hash-seed runs. At matched quality with aliases, local ranking cuts verification observations by 50% relative to support count and 67% relative to current order. Paired runs reduce total CPU by 2–3% and 6–10%, respectively. All policies receive 828 ranking deliveries, including duplicate packets and aliases from a single origin per interval. Across all profiles at 864/864, the local four-slot arm uses a third fewer verification observations than both six-slot controls, and the direction of the total CPU difference varies between runs. / 時間はハッシュ順序を変えた2実行の範囲です。同じ由来の重複がある条件で品質を揃えると、局所順位付けは支持件数順より検証観測を50%、現行順より67%減らしました。同一実行内の総CPUはそれぞれ2〜3%、6〜10%少なくなりました。全方式に順位付け用の観測828件を配信し、各区間に同じ由来からの別IDと同一再送を含めました。全条件で864/864件に揃えると、局所4枠は両対照の6枠より検証観測を3分の1減らし、総CPUの優劣は実行間で入れ替わりました。 / 时间为两次哈希种子运行的范围。存在同源重复且质量相同时，局部排序相对支持计数减少50%的验证观测，相对现行顺序减少67%。同一次运行中，总CPU分别减少2–3%及6–10%。每种方案均接收828条排序观测，每阶段包括同源不同ID副本及原样重发。全部条件均达到864/864时，局部排序的四个名额比两种对照的六个名额少三分之一验证观测，总CPU的优劣随运行变化。

Across hash seeds 0 and 42, **186,624 complete answers and 1,296 checkpoint snapshots** match, including selection order, work counters and proofs. Every checkpoint reproduces full replies and witness IDs, the independent verification observations with their revisions, and both saved files byte for byte. The next interval uses the restored ranking state. The 946 comparisons between policy and budget settings with the same verified rule set also match in full replies and proofs. The optional ranker only orders verification slots. / ハッシュ順序0・42で**完全結果186,624件と1,296時点のスナップショット**が一致し、選択順・探索量・根拠も照合しました。各時点で完全結果と支持ID、検証観測と版、保存した2ファイルのバイト列を再現しました。次の区間には復元した順位付け状態を使います。方式か予算が異なり、検証済み規則集合は同じ946件でも、完全結果と根拠が一致しました。実装した順位付けは検証枠の順序を決める任意機能です。 / 哈希种子0与42下，**186,624份完整结果和1,296个检查点快照**一致，核对了选择顺序、搜索计数及证据。各检查点复现完整结果、支持ID、验证观测与版本及两个文件的字节。下一阶段使用恢复的排序状态。已验证规则集合相同的946次策略或预算设置间比较，完整结果及证据也一致。可选排序器仅决定验证名额的顺序。

```sh
for seed in 0 42; do
  PYTHONHASHSEED=$seed python3 -m experiments.local_rule_ranking_evaluation "/tmp/risa-ranking-$seed.json"
done
python3 -m experiments.local_rule_ranking_evaluation /tmp/risa-ranking-0.json --compare /tmp/risa-ranking-42.json
```
