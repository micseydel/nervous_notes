from dataclasses import dataclass, asdict

from ruamel.yaml import YAML


@dataclass
class SeriesElement:
    title: str
    data: list

    def running_average(self, window_size: int, title_format: str = "{}-day running average"):
        """
        The running window becomes more accurate after `window_size` elements.
        """
        running = []
        running_average = []
        for item in self.data:
            running.append(item)
            running = running[-window_size:]
            running_average.append(sum(running) / len(running))

        return SeriesElement(
            title_format.format(window_size),
            running_average
        )

    def average(self, title: str = "Average"):
        average = sum(self.data) / len(self.data)
        return SeriesElement(
            title,
            [average] * len(self.data)
        )


# https://charts.phib.ro/Meta/Charts/Basics
class LineChart:
    type: str = "line"
    labels: list[str]
    series: list[SeriesElement]

    def __init__(self, labels: list[str], series: list[SeriesElement]):
        self.labels = labels
        self.series = series

    def to_markdown(self):
        chart = {
            "type": self.type,
            "labels": self.labels,
            "series": [asdict(series_element) for series_element in self.series],
        }
        # FIXME: check about thread safety
        yaml = YAML()
        from io import StringIO
        string_stream = StringIO()
        yaml.dump(chart, string_stream)
        # yaml.preserve_quotes = True
        return f"```chart\n{string_stream.getvalue()}\n```\n"


def simple_chart(labels: list[str], title: str, data: list[int],
                 include_seven_day_average=False, include_average=False, include_zero=False) -> str:
    series_element = SeriesElement(title, data)
    series = [series_element]

    if include_average:
        series.append(series_element.average())

    if include_seven_day_average:
        series.append(series_element.running_average(7))

    if include_zero:
        series.append(SeriesElement("zero", [0] * len(data)))

    return LineChart(labels, series).to_markdown()
