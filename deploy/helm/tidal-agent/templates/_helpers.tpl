{{/* Common labels, selector labels, image references and workload skeleton. */}}

{{- define "tidal.labels" -}}
helm.sh/chart: {{ printf "%s-%s" .root.Chart.Name .root.Chart.Version | replace "+" "_" }}
app.kubernetes.io/name: {{ .name }}
app.kubernetes.io/instance: {{ .root.Release.Name }}
app.kubernetes.io/version: {{ .root.Chart.AppVersion | quote }}
app.kubernetes.io/managed-by: {{ .root.Release.Service }}
app.kubernetes.io/part-of: tidal-agent
{{- end }}

{{- define "tidal.selectorLabels" -}}
app.kubernetes.io/name: {{ .name }}
app.kubernetes.io/instance: {{ .root.Release.Name }}
{{- end }}

{{- define "tidal.image" -}}
{{- $cfg := .image -}}
{{- if not $cfg.repository -}}
{{- $cfg = .fallback -}}
{{- end -}}
{{- if $cfg.digest -}}
{{ .root.Values.global.imageRegistry }}/{{ $cfg.repository }}@{{ $cfg.digest }}
{{- else -}}
{{ .root.Values.global.imageRegistry }}/{{ $cfg.repository }}:{{ $cfg.tag }}
{{- end -}}
{{- end }}

{{- define "tidal.deployment" -}}
{{- $root := .root -}}
{{- $name := .name -}}
{{- $svc := .svc -}}
apiVersion: apps/v1
kind: Deployment
metadata:
  name: {{ $name }}
  namespace: {{ $root.Values.namespace }}
  labels:
    {{- include "tidal.labels" (dict "root" $root "name" $name) | nindent 4 }}
spec:
  replicas: {{ $svc.replicas }}
  selector:
    matchLabels:
      {{- include "tidal.selectorLabels" (dict "root" $root "name" $name) | nindent 6 }}
  template:
    metadata:
      labels:
        {{- include "tidal.selectorLabels" (dict "root" $root "name" $name) | nindent 8 }}
        app.kubernetes.io/part-of: tidal-agent
      annotations:
        checksum/config: {{ include (print $root.Template.BasePath "/configmap-platform.yaml") $root | sha256sum }}
    spec:
      serviceAccountName: {{ $name }}
      # E5: control-plane pods outrank agent pods (100) and get a drain budget.
      priorityClassName: {{ $svc.priorityClassName | default "tidal-control-plane" }}
      terminationGracePeriodSeconds: {{ $svc.terminationGracePeriodSeconds | default $root.Values.global.terminationGracePeriodSeconds | default 60 }}
      securityContext:
        {{- toYaml $root.Values.global.podSecurityContext | nindent 8 }}
      imagePullSecrets:
        {{- range $root.Values.global.imagePullSecrets }}
        - name: {{ . }}
        {{- end }}
      nodeSelector:
        {{- toYaml $root.Values.nodeSelector | nindent 8 }}
      tolerations:
        {{- toYaml $root.Values.tolerations | nindent 8 }}
      {{- if $root.Values.global.topologySpread.enabled }}
      topologySpreadConstraints:
        - maxSkew: 1
          topologyKey: kubernetes.io/hostname
          whenUnsatisfiable: {{ $root.Values.global.topologySpread.hostnameWhenUnsatisfiable | default "DoNotSchedule" }}
          labelSelector:
            matchLabels:
              {{- include "tidal.selectorLabels" (dict "root" $root "name" $name) | nindent 14 }}
        - maxSkew: 1
          topologyKey: topology.kubernetes.io/zone
          whenUnsatisfiable: {{ $root.Values.global.topologySpread.zoneWhenUnsatisfiable | default "ScheduleAnyway" }}
          labelSelector:
            matchLabels:
              {{- include "tidal.selectorLabels" (dict "root" $root "name" $name) | nindent 14 }}
      {{- end }}
      {{- with $svc.readinessGates }}
      readinessGates:
        {{- toYaml . | nindent 8 }}
      {{- end }}
      {{- if and $svc.podAntiAffinity (ne $svc.podAntiAffinity "none") }}
      affinity:
        podAntiAffinity:
          {{- if eq $svc.podAntiAffinity "hard" }}
          requiredDuringSchedulingIgnoredDuringExecution:
            - labelSelector:
                matchLabels:
                  {{- include "tidal.selectorLabels" (dict "root" $root "name" $name) | nindent 18 }}
              topologyKey: kubernetes.io/hostname
          {{- else }}
          preferredDuringSchedulingIgnoredDuringExecution:
            - weight: 100
              podAffinityTerm:
                labelSelector:
                  matchLabels:
                    {{- include "tidal.selectorLabels" (dict "root" $root "name" $name) | nindent 20 }}
                topologyKey: kubernetes.io/hostname
          {{- end }}
      {{- end }}
      containers:
        - name: {{ $name }}
          image: {{ include "tidal.image" (dict "root" $root "image" $svc.image "fallback" .image) }}
          imagePullPolicy: {{ $root.Values.global.imagePullPolicy }}
          ports:
            - name: http
              containerPort: {{ .port }}
              protocol: TCP
          {{- with .command }}
          command:
            {{- toYaml . | nindent 12 }}
          {{- end }}
          {{- with .args }}
          args:
            {{- toYaml . | nindent 12 }}
          {{- end }}
          envFrom:
            - configMapRef:
                name: tidal-config
            - configMapRef:
                name: tidal-ha-config
          {{- $env := concat ($svc.env | default list) (.extraEnv | default list) }}
          {{- if $env }}
          env:
            {{- toYaml $env | nindent 12 }}
          {{- end }}
          resources:
            {{- toYaml $svc.resources | nindent 12 }}
          securityContext:
            {{- toYaml $root.Values.global.containerSecurityContext | nindent 12 }}
          {{- if $root.Values.global.startupProbe.enabled }}
          startupProbe:
            httpGet:
              path: {{ $svc.probes.startup | default $svc.probes.liveness }}
              port: http
            periodSeconds: {{ $root.Values.global.startupProbe.periodSeconds | default 2 }}
            timeoutSeconds: 2
            failureThreshold: {{ $root.Values.global.startupProbe.failureThreshold | default 30 }}
          {{- end }}
          lifecycle:
            preStop:
              exec:
                command: ["sh", "-c", "sleep {{ $root.Values.global.preStopSleepSeconds | default 5 }}"]
          livenessProbe:
            httpGet:
              path: {{ $svc.probes.liveness }}
              port: http
            initialDelaySeconds: 10
            periodSeconds: 10
            timeoutSeconds: 3
            failureThreshold: 3
          readinessProbe:
            httpGet:
              path: {{ $svc.probes.readiness }}
              port: http
            initialDelaySeconds: 5
            periodSeconds: 10
            timeoutSeconds: 3
            failureThreshold: 3
          volumeMounts:
            - name: tmp
              mountPath: /tmp
            {{- with $svc.extraVolumeMounts }}
            {{- toYaml . | nindent 12 }}
            {{- end }}
      volumes:
        - name: tmp
          emptyDir: {}
        {{- with $svc.extraVolumes }}
        {{- toYaml . | nindent 8 }}
        {{- end }}
{{- end }}

{{- define "tidal.service" -}}
{{- $root := .root -}}
{{- $name := .name -}}
apiVersion: v1
kind: Service
metadata:
  name: {{ $name }}
  namespace: {{ $root.Values.namespace }}
  labels:
    {{- include "tidal.labels" (dict "root" $root "name" $name) | nindent 4 }}
spec:
  type: {{ .svc.service.type | default "ClusterIP" }}
  selector:
    {{- include "tidal.selectorLabels" (dict "root" $root "name" $name) | nindent 4 }}
  ports:
    - name: http
      port: {{ .port }}
      targetPort: http
      protocol: TCP
{{- end }}