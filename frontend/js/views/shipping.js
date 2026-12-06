(function (global) {
  const { defineComponent, ref, onMounted, h } = Vue;

  const ShippingView = defineComponent({
    name: "ShippingView",
    setup() {
      const lots = ref([]);
      const stress = ref(70);
      const outCount = ref(48);
      const tubeNo = ref("S-09-001");
      const selectedId = ref(1);
      const detail = ref(null);
      const err = ref("");
      const ok = ref("");

      async function load() {
        const res = await GlassApi.shipping.lots();
        lots.value = res.items || [];
        try {
          detail.value = await GlassApi.shipping.lotDetail(selectedId.value);
        } catch (e) {
          detail.value = null;
        }
      }

      async function doStress() {
        err.value = "";
        try {
          const r = await GlassApi.shipping.stress(selectedId.value, stress.value, tubeNo.value);
          ok.value = "应力快测已登记：" + (r.stress_checked_tubes || 0) + " 支";
          tubeNo.value = _nextTube(r.stress_checked_tubes || 0);
          await load();
        } catch (e) {
          err.value = e.message;
        }
      }

      async function doStamp() {
        err.value = "";
        try {
          await GlassApi.shipping.stamp(selectedId.value, stress.value);
          ok.value = "出窑合格章已盖";
          await load();
        } catch (e) {
          err.value = e.message;
        }
      }

      async function doPending() {
        err.value = "";
        try {
          await GlassApi.shipping.pendingRelease(selectedId.value);
          ok.value = "缺应力批次已放入影子待检匣";
          await load();
        } catch (e) {
          err.value = e.message;
        }
      }

      async function alignOut() {
        err.value = "";
        try {
          await GlassApi.shipping.outCount(selectedId.value, outCount.value);
          ok.value = "出窑支数已对齐";
          await load();
        } catch (e) {
          err.value = e.message;
        }
      }

      function _nextTube(n) {
        const s = String(n + 1);
        return "S-09-" + ("000" + s).slice(-3);
      }

      onMounted(load);

      function passBadge(d) {
        if (!d) return "—";
        const cls =
          d.pass_state === "released"
            ? "ok"
            : d.pass_state === "stamped_missing_stress"
            ? "err"
            : "warn";
        return h("span", { class: "badge " + cls }, d.pass_label || d.pass_state);
      }

      function stressCell(d) {
        if (!d) return "—";
        const mpa = d.stress_mpa != null ? d.stress_mpa + " MPa" : "空";
        return d.stress_checked_tubes + "/" + d.stress_required_tubes + " 支 · " + mpa;
      }

      return function render() {
        const d = detail.value;
        return h("div", {}, [
          h("h2", { class: "page-title" }, "出窑合格"),
          err.value ? h("div", { class: "alert error" }, err.value) : null,
          ok.value ? h("div", { class: "alert ok" }, ok.value) : null,
          h("div", { class: "card" }, [
            h("h3", {}, "合格章与应力联检"),
            h("label", {}, "批次 ID"),
            h("input", {
              type: "number",
              value: selectedId.value,
              onInput: function (e) {
                selectedId.value = Number(e.target.value);
                load();
              },
            }),
            h("label", {}, "应力 MPa"),
            h("input", {
              type: "number",
              value: stress.value,
              onInput: function (e) {
                stress.value = Number(e.target.value);
              },
            }),
            h("label", {}, "样管号（逐支）"),
            h("input", {
              value: tubeNo.value,
              onInput: function (e) {
                tubeNo.value = e.target.value;
              },
            }),
            h("label", {}, "出窑支数"),
            h("input", {
              type: "number",
              value: outCount.value,
              onInput: function (e) {
                outCount.value = Number(e.target.value);
              },
            }),
            h("div", { class: "toolbar" }, [
              h("button", { class: "secondary", onClick: doStress }, "登记应力（逐支）"),
              h("button", { class: "secondary", onClick: doPending }, "入影子待检匣"),
              h("button", { class: "secondary", onClick: alignOut }, "对齐支数"),
              h("button", { onClick: doStamp }, "盖合格章"),
            ]),
          ]),
          d
            ? h("div", { class: "card" }, [
                h("h3", {}, "本批联检状态"),
                row("壁厚", d.wall_mm != null ? d.wall_mm + " mm" : "空", d.wall_checked ? "已检" : "未检"),
                row("应力快测", stressCell(d), d.stress_fast_checked ? "齐套" : "缺"),
                row("联检是否齐全", d.joint_inspection_ok ? "齐全" : "缺应力仍不算联检完成", ""),
                h("div", { style: "padding:0.35rem 0" }, [h("span", {}, "放行状态："), passBadge(d)]),
                d.shadow_hold_active
                  ? h("div", { class: "alert error" }, "该批在影子待检匣，未升正放行；正放行须快测齐套后原子升正。")
                  : null,
              ])
            : null,
          h("div", { class: "card" }, [
            h(
              "table",
              { class: "data" },
              h("thead", {}, [
                h("tr", {}, [
                  h("th", {}, "批次"),
                  h("th", {}, "入窑"),
                  h("th", {}, "出窑"),
                  h("th", {}, "应力"),
                  h("th", {}, "合格章"),
                  h("th", {}, "状态"),
                ]),
              ]),
              h(
                "tbody",
                {},
                lots.value.map(function (l) {
                  return h("tr", { key: l.id }, [
                    h("td", {}, l.lot_code),
                    h("td", {}, l.in_tube_count),
                    h("td", {}, l.out_tube_count != null ? l.out_tube_count : "—"),
                    h("td", {}, l.stress_checked ? "已检" : "未检"),
                    h("td", {}, l.stamp_applied ? "已盖" : "未盖"),
                    h("td", {}, l.ship_status),
                  ]);
                })
              )
            ),
          ]),
        ]);
      };

      function row(k, v, note) {
        return h("div", { style: "display:flex;justify-content:space-between;padding:0.35rem 0" }, [
          h("span", {}, k),
          h("strong", {}, v + (note ? "（" + note + "）" : "")),
        ]);
      }
    },
  });

  global.GlassShippingView = ShippingView;
})(window);
