/* Importance blocks for MCDA weights (dss/templates/partials/importance_field.html).
 *
 * Each .importance-section holds .importance-item elements. An item has one
 * row of five blocks (precise weights) or two rows "lo"/"hi" (bounded
 * weights). Levels default to 1. The weight of an item is its level divided
 * by the sum of all levels in the section, so the weights add up to 100%.
 * For bounded weights, the range is lo/S to hi/S, where S is the sum of the
 * midpoints. The values are written into the hidden WeightField inputs.
 */
(function () {
  const COLOURS = ["#4C6EF5", "#12B886", "#FAB005", "#F76707", "#BE4BDB",
                   "#15AABF", "#82C91E", "#E64980", "#7950F2", "#868E96"];

  function setupSection(section) {
    const range = section.dataset.range === "true";
    const bar = section.querySelector(".importance-bar");
    const items = [...section.querySelectorAll(".importance-item")].map((el, i) => ({
      el, colour: COLOURS[i % COLOURS.length],
      levels: {single: 1, lo: 1, hi: 1},
      input: el.querySelector("input[type=hidden]"),
      pct: el.querySelector(".importance-pct"),
      label: el.querySelector(".importance-label").textContent.trim(),
    }));

    items.forEach(item => {
      item.el.querySelectorAll(".importance-blocks").forEach(row => {
        row.querySelectorAll(".imp-block").forEach(block => {
          block.addEventListener("click", () => {
            const bound = row.dataset.bound;
            const level = parseInt(block.dataset.level, 10);
            item.levels[bound] = level;
            // Keep lo <= hi
            if (bound === "lo" && level > item.levels.hi) item.levels.hi = level;
            if (bound === "hi" && level < item.levels.lo) item.levels.lo = level;
            render();
          });
        });
      });
    });

    function render() {
      const mids = items.map(it => range ? (it.levels.lo + it.levels.hi) / 2 : it.levels.single);
      const total = mids.reduce((a, b) => a + b, 0) || 1;
      items.forEach((item, i) => {
        item.el.querySelectorAll(".importance-blocks").forEach(row => {
          const level = item.levels[row.dataset.bound];
          row.querySelectorAll(".imp-block").forEach(block => {
            const on = parseInt(block.dataset.level, 10) <= level;
            block.style.backgroundColor = on ? item.colour : "";
            block.setAttribute("aria-pressed", on && parseInt(block.dataset.level, 10) === level);
          });
        });
        if (range) {
          const lo = Math.min(1, item.levels.lo / total);
          const hi = Math.min(1, item.levels.hi / total);
          item.input.value = `${lo.toFixed(4)}, ${hi.toFixed(4)}`;
          item.pct.textContent = `${Math.round(100 * lo)}–${Math.round(100 * hi)}%`;
        } else {
          const weight = mids[i] / total;
          item.input.value = weight.toFixed(4);
          item.pct.textContent = `${Math.round(100 * weight)}%`;
        }
      });
      if (bar) {
        bar.replaceChildren(...items.map((item, i) => {
          const share = 100 * mids[i] / total;
          const seg = document.createElement("div");
          seg.className = "importance-segment";
          seg.style.width = `${share}%`;
          seg.style.backgroundColor = item.colour;
          seg.title = `${item.label}: ${Math.round(share)}%`;
          seg.textContent = share >= 8 ? `${Math.round(share)}%` : "";
          return seg;
        }));
      }
    }
    render();
  }

  document.querySelectorAll(".importance-section").forEach(setupSection);
})();
