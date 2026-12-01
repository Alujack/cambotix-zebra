import type { IChartApiBase, IPrimitivePaneRenderer, IPrimitivePaneView, ISeriesApi, ISeriesPrimitive, SeriesAttachedParameter, SeriesType, Time, UTCTimestamp } from "lightweight-charts";

// ATR Trend on the candle series, drawn the way the TradingView script reads: a faint green/red zone between the trailing
// stop and each close, and a "Buy"/"Sell" label with a pointer on every flip: filled when it passed the filters, outlined when not.
type Target = Parameters<IPrimitivePaneRenderer["draw"]>[0];
type Bar = { h: number; l: number; c: number };
export type TrendPoint = { t: number; v: number; dir: "up" | "down" };
export type TrendSignal = { t: number; direction: "BUY" | "SELL"; passed: boolean };

const BUY = "#22a861";
const SELL = "#e0344b";
const REJECTED_FILL = "#0d1117";
const ZONE = { up: "rgba(52,240,141,0.07)", down: "rgba(255,107,122,0.08)" };

export class TrendOverlay implements ISeriesPrimitive<Time> {
  private chart: IChartApiBase<Time> | null = null;
  private series: ISeriesApi<SeriesType, Time> | null = null;
  private readonly views: IPrimitivePaneView[];

  constructor(private readonly bars: Map<number, Bar>, private readonly trail: TrendPoint[], private readonly signals: TrendSignal[], private readonly zone: boolean) {
    this.views = [
      { zOrder: () => "bottom", renderer: () => ({ draw: () => {}, drawBackground: (target) => this.drawZone(target) }) },
      { zOrder: () => "top", renderer: () => ({ draw: (target) => this.drawLabels(target) }) },
    ];
  }

  attached({ chart, series }: SeriesAttachedParameter<Time>) {
    this.chart = chart;
    this.series = series;
  }

  detached() {
    this.chart = null;
    this.series = null;
  }

  paneViews() {
    return this.views;
  }

  private x(t: number) {
    return this.chart?.timeScale().timeToCoordinate(t as UTCTimestamp) ?? null;
  }

  private y(price: number) {
    return this.series?.priceToCoordinate(price) ?? null;
  }

  // One column per bar from the stop to the close: it steps with the stop and breaks cleanly at each flip. Neighbouring
  // columns share a rounded edge (halfway between their bars), so the translucent fill never overlaps into stripes.
  private drawZone(target: Target) {
    if (!this.zone || !this.chart) return;
    const spacing = this.chart.timeScale().options().barSpacing;
    target.useMediaCoordinateSpace(({ context, mediaSize }) => {
      const xs = this.trail.map((point) => this.x(point.t));
      const edge = (a: number | null, b: number | null, fallback: number) => Math.round(a !== null && b !== null ? (a + b) / 2 : fallback);
      this.trail.forEach((point, i) => {
        const bar = this.bars.get(point.t);
        const x = xs[i];
        if (!bar || x === null || x < -spacing || x > mediaSize.width + spacing) return;
        const top = this.y(point.v);
        const bottom = this.y(bar.c);
        if (top === null || bottom === null) return;
        const left = edge(i > 0 ? xs[i - 1] : null, x, x - spacing / 2);
        const right = edge(x, i + 1 < xs.length ? xs[i + 1] : null, x + spacing / 2);
        context.fillStyle = ZONE[point.dir];
        context.fillRect(left, Math.min(top, bottom), right - left, Math.abs(bottom - top));
      });
    });
  }

  // A rounded label under the low (Buy) or over the high (Sell), with a small pointer toward the candle.
  private drawLabels(target: Target) {
    target.useMediaCoordinateSpace(({ context, mediaSize }) => {
      context.font = "600 12px Inter, system-ui, sans-serif";
      context.textAlign = "center";
      context.textBaseline = "middle";
      for (const signal of this.signals) {
        const bar = this.bars.get(signal.t);
        const x = this.x(signal.t);
        if (!bar || x === null || x < -40 || x > mediaSize.width + 40) continue;
        const buy = signal.direction === "BUY";
        const anchor = this.y(buy ? bar.l : bar.h);
        if (anchor === null) continue;
        const text = buy ? "Buy" : "Sell";
        const width = Math.ceil(context.measureText(text).width) + 14;
        const height = 20;
        const gap = 6;
        const pointer = 5;
        const tip = buy ? anchor + gap : anchor - gap;
        const boxTop = buy ? tip + pointer : tip - pointer - height;
        const tone = buy ? BUY : SELL;
        context.fillStyle = tone;
        context.beginPath();
        context.moveTo(x, tip);
        context.lineTo(x - pointer, buy ? tip + pointer : tip - pointer);
        context.lineTo(x + pointer, buy ? tip + pointer : tip - pointer);
        context.closePath();
        context.fill();
        // Passed: filled box, white text. Rejected by a filter: dark box with a coloured border and text, same size.
        context.beginPath();
        context.roundRect(x - width / 2, boxTop, width, height, 4);
        context.fillStyle = signal.passed ? tone : REJECTED_FILL;
        context.fill();
        if (!signal.passed) {
          context.lineWidth = 1.5;
          context.strokeStyle = tone;
          context.stroke();
        }
        context.fillStyle = signal.passed ? "#ffffff" : tone;
        context.fillText(text, x, boxTop + height / 2 + 0.5);
      }
    });
  }
}
