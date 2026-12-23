/* Importance blocks for MCDA weights (dss/templates/partials/importance_field.html).
 *
 * Each .importance-section holds .importance-item elements. An item has one
 * row of five blocks (precise weights) or two rows "lo"/"hi" (bounded
 * weights). Levels default to 1. The weight of an item is its level divided
 * by the sum of all levels in the section, so the weights add up to 100%.
 * For bounded weights, the range is lo/S to hi/S, where S is the sum of the
 * midpoints. The values are written into the hidden WeightField inputs.
 *
 * Saved weights in the hidden inputs (e.g. the user's previous settings) set
 * the starting levels: the levels 1-5 whose ratios fit the weights best.
 * A [data-importance-reset] button sets all levels back to 1.
 *
 * Items get the colours of COLOURS in turn. A section with
 * data-colour-index (the criteria of one group, for hierarchical weights)
 * gets shades of the colour of that group instead.
 */
(function () {
  const COLOURS = ["#4C6EF5", "#12B886", "#FAB005", "#F76707", "#BE4BDB",
                   "#15AABF", "#82C91E", "#E64980", "#7950F2", "#868E96"];

  // `n` shades of a hex colour: from dark to light, around its own lightness
  function shades(hex, n) {
    const [r, g, b] = [1, 3, 5].map(i => parseInt(hex.slice(i, i + 2), 16) / 255);
    const max = Math.max(r, g, b), min = Math.min(r, g, b), l = (max + min) / 2;
    let h = 0, s = 0;
    if (max !== min) {
      const d = max - min;
      s = l > 0.5 ? d / (2 - max - min) : d / (max + min);
      h = max === r ? (g - b) / d + (g < b ? 6 : 0) : max === g ? (b - r) / d + 2 : (r - g) / d + 4;
      h *= 60;
    }
    if (n === 1) return [hex];
    return Array.from({length: n}, (_, i) =>
      `hsl(${Math.round(h)}, ${Math.round(100 * s)}%, ${Math.round(30 + 30 * i / (n - 1))}%)`);
  }

  // Levels 1-5 with the ratios of `values` (positive numbers): the best of
  // the scales k = 1..5, where the largest value gets level k.
  function fitLevels(values) {
    const max = Math.max(...values);
    let best = null;
    for (let k = 1; k <= 5; k++) {
      const levels = values.map(v => Math.min(5, Math.max(1, Math.round(k * v / max))));
      const total = levels.reduce((a, b) => a + b, 0);
      const sum = values.reduce((a, b) => a + b, 0);
      const error = values.reduce((e, v, i) => e + Math.abs(v / sum - levels[i] / total), 0);
      if (best === null || error < best.error - 1e-9) best = {levels, error};
    }
    return best.levels;
  }

  // The saved weights of a section's items as [{single} | {lo, hi}], or null
  // when an item has no (valid) weight.
  function savedWeights(items, range) {
    const weights = items.map(item => {
      const parts = item.input.value.split(",").map(p => parseFloat(p));
      if (!item.input.value.trim() || parts.some(p => !(p > 0))) return null;
      if (range) return {lo: parts[0], hi: parts.length > 1 ? parts[1] : parts[0]};
      return {single: parts.length > 1 ? (parts[0] + parts[1]) / 2 : parts[0]};
    });
    return weights.includes(null) ? null : weights;
  }

  const resets = [];

  function setupSection(section) {
    const range = section.dataset.range === "true";
    const bar = section.querySelector(".importance-bar");
    const elements = [...section.querySelectorAll(".importance-item")];
    const index = section.dataset.colourIndex;
    const colours = index === undefined ? null
      : shades(COLOURS[parseInt(index, 10) % COLOURS.length], elements.length);
    const items = elements.map((el, i) => ({
      el, colour: colours ? colours[i] : COLOURS[i % COLOURS.length],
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
    // Start from the saved weights, if every item has one
    const saved = savedWeights(items, range);
    if (saved) {
      const values = range ? saved.flatMap(w => [w.lo, w.hi]) : saved.map(w => w.single);
      const levels = fitLevels(values);
      items.forEach((item, i) => {
        if (range) {
          item.levels.lo = levels[2 * i];
          item.levels.hi = levels[2 * i + 1];
        } else {
          item.levels.single = levels[i];
        }
      });
    }
    render();

    resets.push(() => {
      items.forEach(item => { item.levels = {single: 1, lo: 1, hi: 1}; });
      render();
    });
  }

  document.querySelectorAll(".importance-section").forEach(setupSection);
  document.querySelectorAll("[data-importance-reset]").forEach(button => {
    button.addEventListener("click", () => resets.forEach(reset => reset()));
  });
})();
