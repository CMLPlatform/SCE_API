/* Threshold sliders of the performance matrix (partials/performance_table.html).
 *
 * Each .threshold-sliders block has two stacked sliders, in the unit of the
 * criterion, from 0 to the spread of its values:
 *   - a dual slider: two overlaid ranges, indifference (q) <= preference (p)
 *   - a veto slider (v); its last position, beyond the spread, is "no veto"
 * The exact values are kept in hidden inputs (form #thresholds-form): range
 * inputs snap to their step, so an untouched threshold keeps its saved value.
 * Moving one handle past another pushes that one along: q <= p <= v.
 */
(function () {
  const format = x => x.toLocaleString(undefined, {maximumSignificantDigits: 3});

  function setup(box) {
    const unit = box.dataset.unit ? ` ${box.dataset.unit}` : "";
    const slider = k => box.querySelector(`[data-slider="${k}"]`);
    const hidden = k => box.querySelector(`input[type=hidden][data-value="${k}"]`);
    const output = k => box.querySelector(`[data-out="${k}"]`);
    const q = slider("q"), p = slider("p"), v = slider("v");
    const fill = box.querySelector(".ts-fill");
    const max = parseFloat(q.max);
    const vetoMax = parseFloat(v.max);
    const val = {
      q: parseFloat(hidden("q").value) || 0,
      p: parseFloat(hidden("p").value) || 0,
      v: hidden("v").value === "" ? null : parseFloat(hidden("v").value),
    };

    function render() {
      q.value = val.q;
      p.value = val.p;
      v.value = val.v === null ? vetoMax : val.v;
      hidden("q").value = val.q;
      hidden("p").value = val.p;
      hidden("v").value = val.v === null ? "" : val.v;
      const texts = {
        q: format(val.q) + unit,
        p: format(val.p) + unit,
        v: val.v === null ? "none" : format(val.v) + unit,
      };
      for (const [k, input] of [["q", q], ["p", p], ["v", v]]) {
        output(k).textContent = texts[k];
        input.setAttribute("aria-valuetext", texts[k]);
      }
      fill.style.left = `${100 * val.q / max}%`;
      fill.style.width = `${100 * (val.p - val.q) / max}%`;
      // The handle on top must be the one that can move: q on the right half
      q.style.zIndex = val.q > max / 2 ? 2 : 1;
    }

    q.addEventListener("input", () => {
      val.q = parseFloat(q.value);
      if (val.q > val.p) val.p = val.q;
      if (val.v !== null && val.v < val.p) val.v = val.p;
      render();
    });
    p.addEventListener("input", () => {
      val.p = parseFloat(p.value);
      if (val.p < val.q) val.q = val.p;
      if (val.v !== null && val.v < val.p) val.v = val.p;
      render();
    });
    v.addEventListener("input", () => {
      const x = parseFloat(v.value);
      if (x > max) {
        val.v = null;  // The last position: no veto
      } else {
        val.v = x;
        if (val.p > x) val.p = x;
        if (val.q > x) val.q = x;
      }
      render();
    });
    render();
  }

  document.querySelectorAll(".threshold-sliders").forEach(setup);
})();
