package metrics

import (
	"fmt"
	"sort"
	"strconv"
	"strings"
	"sync"
	"time"
)

// Registry is a small, dependency-free Prometheus exposition-format
// registry: enough for counters, gauges and histograms with labels.
type Registry struct {
	mu         sync.Mutex
	counters   map[string]*counterFamily
	gauges     map[string]*gaugeFamily
	histograms map[string]*histogramFamily
	started    time.Time
}

func NewRegistry() *Registry {
	return &Registry{
		counters:   map[string]*counterFamily{},
		gauges:     map[string]*gaugeFamily{},
		histograms: map[string]*histogramFamily{},
		started:    time.Now(),
	}
}

type counterFamily struct {
	help   string
	values map[string]float64
}

type gaugeFamily struct {
	help   string
	values map[string]float64
}

type histogramFamily struct {
	help    string
	buckets []float64
	data    map[string]*histogramData
}

type histogramData struct {
	counts map[float64]uint64
	sum    float64
	count  uint64
}

func labelKey(labels map[string]string) string {
	keys := make([]string, 0, len(labels))
	for k := range labels {
		keys = append(keys, k)
	}
	sort.Strings(keys)
	var sb strings.Builder
	for _, k := range keys {
		sb.WriteString(k)
		sb.WriteString("=")
		sb.WriteString(labels[k])
		sb.WriteString(";")
	}
	return sb.String()
}

func formatLabels(labels map[string]string) string {
	if len(labels) == 0 {
		return ""
	}
	keys := make([]string, 0, len(labels))
	for k := range labels {
		keys = append(keys, k)
	}
	sort.Strings(keys)
	parts := make([]string, 0, len(keys))
	for _, k := range keys {
		v := strings.ReplaceAll(labels[k], `\`, `\\`)
		v = strings.ReplaceAll(v, `"`, `\"`)
		v = strings.ReplaceAll(v, "\n", `\n`)
		parts = append(parts, fmt.Sprintf(`%s="%s"`, k, v))
	}
	return "{" + strings.Join(parts, ",") + "}"
}

func (r *Registry) IncCounter(name, help string, labels map[string]string) {
	r.mu.Lock()
	defer r.mu.Unlock()
	f, ok := r.counters[name]
	if !ok {
		f = &counterFamily{help: help, values: map[string]float64{}}
		r.counters[name] = f
	}
	key := labelKey(labels) + "|" + formatLabels(labels)
	f.values[key] += 1
}

func (r *Registry) SetGauge(name, help string, labels map[string]string, value float64) {
	r.mu.Lock()
	defer r.mu.Unlock()
	f, ok := r.gauges[name]
	if !ok {
		f = &gaugeFamily{help: help, values: map[string]float64{}}
		r.gauges[name] = f
	}
	key := labelKey(labels) + "|" + formatLabels(labels)
	f.values[key] = value
}

var defaultBuckets = []float64{0.005, 0.01, 0.025, 0.05, 0.1, 0.25, 0.5, 1, 2.5, 5, 10}

func (r *Registry) ObserveHistogram(name, help string, labels map[string]string, value float64) {
	r.mu.Lock()
	defer r.mu.Unlock()
	f, ok := r.histograms[name]
	if !ok {
		f = &histogramFamily{help: help, buckets: defaultBuckets, data: map[string]*histogramData{}}
		r.histograms[name] = f
	}
	key := labelKey(labels) + "|" + formatLabels(labels)
	d, ok := f.data[key]
	if !ok {
		d = &histogramData{counts: map[float64]uint64{}}
		f.data[key] = d
	}
	for _, b := range f.buckets {
		if value <= b {
			d.counts[b]++
		}
	}
	d.sum += value
	d.count++
}

func (r *Registry) Uptime() float64 {
	return time.Since(r.started).Seconds()
}

// Render produces Prometheus text exposition format 0.0.4.
func (r *Registry) Render() string {
	r.mu.Lock()
	defer r.mu.Unlock()
	var sb strings.Builder

	counterNames := sortedKeys(r.counters)
	for _, name := range counterNames {
		f := r.counters[name]
		sb.WriteString(fmt.Sprintf("# HELP %s %s\n# TYPE %s counter\n", name, f.help, name))
		for _, k := range sortedValueKeys(f.values) {
			labelPart := strings.SplitN(k, "|", 2)[1]
			sb.WriteString(fmt.Sprintf("%s%s %s\n", name, labelPart, formatFloat(f.values[k])))
		}
	}

	gaugeNames := sortedKeysGauge(r.gauges)
	for _, name := range gaugeNames {
		f := r.gauges[name]
		sb.WriteString(fmt.Sprintf("# HELP %s %s\n# TYPE %s gauge\n", name, f.help, name))
		for _, k := range sortedValueKeys(f.values) {
			labelPart := strings.SplitN(k, "|", 2)[1]
			sb.WriteString(fmt.Sprintf("%s%s %s\n", name, labelPart, formatFloat(f.values[k])))
		}
	}

	histNames := sortedKeysHist(r.histograms)
	for _, name := range histNames {
		f := r.histograms[name]
		sb.WriteString(fmt.Sprintf("# HELP %s %s\n# TYPE %s histogram\n", name, f.help, name))
		for _, k := range sortedDataKeys(f.data) {
			labelPart := strings.SplitN(k, "|", 2)[1]
			baseLabels := labelPart
			d := f.data[k]
			for _, b := range f.buckets {
				bl := addLabel(baseLabels, "le", formatFloat(b))
				sb.WriteString(fmt.Sprintf("%s_bucket%s %d\n", name, bl, d.counts[b]))
			}
			infLabel := addLabel(baseLabels, "le", "+Inf")
			sb.WriteString(fmt.Sprintf("%s_bucket%s %d\n", name, infLabel, d.count))
			sb.WriteString(fmt.Sprintf("%s_sum%s %s\n", name, baseLabels, formatFloat(d.sum)))
			sb.WriteString(fmt.Sprintf("%s_count%s %d\n", name, baseLabels, d.count))
		}
	}

	return sb.String()
}

func addLabel(labelPart, key, value string) string {
	entry := fmt.Sprintf(`%s="%s"`, key, value)
	if labelPart == "" {
		return "{" + entry + "}"
	}
	return labelPart[:len(labelPart)-1] + "," + entry + "}"
}

func formatFloat(f float64) string {
	return strconv.FormatFloat(f, 'g', -1, 64)
}

func sortedKeys(m map[string]*counterFamily) []string {
	keys := make([]string, 0, len(m))
	for k := range m {
		keys = append(keys, k)
	}
	sort.Strings(keys)
	return keys
}

func sortedKeysGauge(m map[string]*gaugeFamily) []string {
	keys := make([]string, 0, len(m))
	for k := range m {
		keys = append(keys, k)
	}
	sort.Strings(keys)
	return keys
}

func sortedKeysHist(m map[string]*histogramFamily) []string {
	keys := make([]string, 0, len(m))
	for k := range m {
		keys = append(keys, k)
	}
	sort.Strings(keys)
	return keys
}

func sortedValueKeys(m map[string]float64) []string {
	keys := make([]string, 0, len(m))
	for k := range m {
		keys = append(keys, k)
	}
	sort.Strings(keys)
	return keys
}

func sortedDataKeys(m map[string]*histogramData) []string {
	keys := make([]string, 0, len(m))
	for k := range m {
		keys = append(keys, k)
	}
	sort.Strings(keys)
	return keys
}

