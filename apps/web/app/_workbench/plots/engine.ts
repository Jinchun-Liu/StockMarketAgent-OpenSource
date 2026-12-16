import { init, use as register } from "echarts/core";
import { BarChart, BoxplotChart, CustomChart, HeatmapChart, LineChart, PieChart, RadarChart, ScatterChart, TreemapChart } from "echarts/charts";
import { DataZoomComponent, GridComponent, LegendComponent, MarkLineComponent, TooltipComponent, VisualMapComponent } from "echarts/components";
import { SVGRenderer } from "echarts/renderers";
import { paletteOf, type SelectPoint, type Series } from "./model";
import { optionsFor, type Datum } from "./options";

register([BarChart, BoxplotChart, CustomChart, HeatmapChart, LineChart, PieChart, RadarChart, ScatterChart, TreemapChart,
  DataZoomComponent, GridComponent, LegendComponent, MarkLineComponent, TooltipComponent, VisualMapComponent, SVGRenderer]);

export function mount(node: HTMLElement, series: Series[], tree: boolean, select: SelectPoint) {
  const options = optionsFor(series, paletteOf(node), tree);
  if (typeof options === "string") return options;
  const chart = init(node, undefined, {renderer:"svg"});
  try {
    chart.setOption(options);
    chart.on("click", event => {
      const data = event.data as Datum | undefined;
      if (data?.point) select(data.point);
    });
    const observer = new ResizeObserver(() => chart.resize());
    observer.observe(node);
    return () => {observer.disconnect(); chart.dispose();};
  } catch (e) {
    chart.dispose();
    throw e;
  }
}
