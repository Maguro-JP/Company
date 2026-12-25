# スキルの要請

Ciel に作ってほしい・直してほしいスキル。1 件 1 節で、Ciel の skill-upkeep が週 1 回拾う（skill-request）。
急ぐときは Ciel のセッションに「要請を見て」と言う。状態は 未対応・対応中（Ciel #N）・対応済み（Ciel #N）・見送り（理由）。

## 2026-12-23 pr_gate がマージと Release の前に precheck の記録を見ない
- 何が欲しいか: verify-before-done の hooks/pr_gate.py の 180 行は、マージと Release・タグの作成のときだけ、今の HEAD で precheck が通った記録（stamp_ok）を見ない。試験 test_pr_gate.py の 106 行が、この免除の側を固定している。マージの前にも同じ記録を見るかどうかを決め、見るなら判定と試験を直す
- 場面: PR をマージする直前、Release とタグを作る直前
- 今どう困るか: PR を作るときは記録が無いと止まるが、マージは止まらない。日次のバグの報告（Issue の入れ物）が、未解消として毎回挙げている
- 例: PR を作ったあとに push を足し、その先頭で precheck を流さずにマージしても、フックは止めない
- 完成条件: マージの前に、PR の head で precheck が通った記録が無ければ止まる。または、免除が設計どおりである理由が SKILL.md に 1 行ある
- 状態: 対応済み（Ciel #187。マージの前は、actions-watch の ci_merge_gate.py が PR の先頭で見る。Release の前に見ない理由は verify-before-done の SKILL.md）
