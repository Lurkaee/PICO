import React, { useState, useEffect, useCallback } from 'react';
import { Activity, GitBranch, ShieldAlert, Database, Cpu, AlertTriangle, RefreshCw } from 'lucide-react';
import { api } from '../../api/client';
import { SystemHealth, ToolExecution, ToolExecutionListEnvelope, MemoryStatusResponse } from '../../types';
import { useConnectivity } from '../../context/ConnectivityContext';
import { Button } from '../ui/Button';
import { Card } from '../ui/Card';
import { Badge } from '../ui/Badge';
import { Progress } from '../ui/Feedback';

export const Overview: React.FC = () => {
  const { isBackendReachable } = useConnectivity();
  const [health, setHealth] = useState<SystemHealth | null>(null);
  const [pendingApprovals, setPendingApprovals] = useState<ToolExecution[]>([]);
  const [recentWorkflows, setRecentWorkflows] = useState<any[]>([]);
  const [memoryStats, setMemoryStats] = useState<{ semantic: number; working: number; procedural: number } | null>(null);
  const [loading, setLoading] = useState(true);
  const [error, setError] = useState<string | null>(null);
  const [lastUpdated, setLastUpdated] = useState<Date | null>(null);

  const fetchOverviewData = useCallback(async () => {
    try {
      setError(null);
      const [healthRes, approvalsRes, workflowsRes, memoryRes] = await Promise.allSettled([
        api.getHealth(),
        api.listExecutions('awaiting_approval', 5),
        api.listWorkflows(5, 0),
        api.getMemoryStatus(),
      ]);

      if (healthRes.status === 'fulfilled') {
        setHealth(healthRes.value);
      }

      if (approvalsRes.status === 'fulfilled') {
        const res = approvalsRes.value as ToolExecutionListEnvelope | ToolExecution[];
        const items = 'items' in res ? res.items : res;
        setPendingApprovals(Array.isArray(items) ? items.slice(0, 5) : []);
      }

      if (workflowsRes.status === 'fulfilled') {
        const items = workflowsRes.value || [];
        setRecentWorkflows(Array.isArray(items) ? items.slice(0, 5) : []);
      }

      if (memoryRes.status === 'fulfilled') {
        const mem = memoryRes.value as MemoryStatusResponse;
        if (mem) {
          setMemoryStats({
            semantic: mem.semantic_memory_total_facts || 0,
            working: mem.working_memory_active_items || 0,
            procedural: mem.procedural_memory_total || 0,
          });
        }
      }

      setLastUpdated(new Date());
    } catch (err) {
      setError(err instanceof Error ? err.message : 'Failed to load overview');
    } finally {
      setLoading(false);
    }
  }, []);

  useEffect(() => {
    fetchOverviewData();
    const interval = setInterval(fetchOverviewData, 15000);
    return () => clearInterval(interval);
  }, [fetchOverviewData]);

  const getHealthStatusClass = (status: string | undefined): string => {
    const s = (status || 'unknown').toLowerCase();
    if (s === 'healthy') return 'status-healthy';
    if (s === 'degraded') return 'status-degraded';
    if (s === 'failed' || s === 'unhealthy') return 'status-failed';
    return 'status-unknown';
  };

  const getHealthLabel = (status: string | undefined): string => {
    const s = (status || 'unknown').toLowerCase();
    if (s === 'healthy') return 'Healthy';
    if (s === 'degraded') return 'Degraded';
    if (s === 'failed' || s === 'unhealthy') return 'Failed';
    return 'Unknown';
  };

  const stats = [
    {
      label: 'System Health',
      value: getHealthLabel(health?.status),
      icon: <Activity style={{ width: 20, height: 20 }} />,
      trend: health?.status?.toLowerCase() === 'healthy' ? 'up' : 'neutral',
    },
    {
      label: 'Pending Approvals',
      value: pendingApprovals.length,
      icon: <ShieldAlert style={{ width: 20, height: 20 }} />,
      trend: pendingApprovals.length > 0 ? 'up' : 'neutral',
    },
    {
      label: 'Active Workflows',
      value: recentWorkflows.filter(w => ['pending', 'running'].includes(w.status)).length,
      icon: <GitBranch style={{ width: 20, height: 20 }} />,
      trend: 'neutral',
    },
    {
      label: 'Memory Facts',
      value: memoryStats?.semantic || 0,
      icon: <Database style={{ width: 20, height: 20 }} />,
      trend: 'neutral',
    },
  ];

  if (!isBackendReachable) {
    return (
      <div className="workspace-root" style={{ display: 'flex', flexDirection: 'column', height: '100%' }}>
        <header className="workspace-header">
          <h1 className="workspace-title">Overview</h1>
          <p className="workspace-description">Real-time operational dashboard for system health, approvals, workflows, and memory.</p>
        </header>
        <main className="workspace-content" style={{ flex: 1, display: 'flex', flexDirection: 'column' }}>
          <div style={{ padding: 'var(--space-4)', backgroundColor: 'rgba(239, 68, 68, 0.15)', border: '1px solid rgba(239, 68, 68, 0.3)', borderRadius: 'var(--radius-md)', color: '#fca5a5', margin: 'var(--space-4)', display: 'flex', alignItems: 'center', gap: 'var(--space-2)' }}>
            <AlertTriangle style={{ width: 20, height: 20 }} />
            <span>Backend offline — Dashboard unavailable until connectivity restored.</span>
            <Button variant="ghost" size="sm" onClick={fetchOverviewData} style={{ marginLeft: 'auto' }}>
              <RefreshCw style={{ width: 16, height: 16, marginRight: 'var(--space-1)' }} />
              Retry
            </Button>
          </div>
        </main>
      </div>
    );
  }

  return (
    <div className="workspace-root" style={{ display: 'flex', flexDirection: 'column', height: '100%' }}>
      <header className="workspace-header">
        <div style={{ display: 'flex', alignItems: 'flex-start', justifyContent: 'space-between', gap: 'var(--space-4)', flexWrap: 'wrap' }}>
          <div>
            <h1 className="workspace-title">Overview</h1>
            <p className="workspace-description">Real-time operational dashboard for system health, approvals, workflows, and memory.</p>
          </div>
          <div style={{ display: 'flex', alignItems: 'center', gap: 'var(--space-3)' }}>
            {lastUpdated && (
              <span className="last-updated" style={{ fontSize: 'var(--text-xs)', color: 'var(--text-muted)', fontFamily: 'var(--font-mono)' }}>
                Updated {lastUpdated.toLocaleTimeString()}
              </span>
            )}
            <Button variant="ghost" size="sm" onClick={fetchOverviewData} disabled={loading} aria-label="Refresh data">
              <RefreshCw style={{ width: 16, height: 16, marginRight: 'var(--space-1)' }} className={loading ? 'pio-spinner' : ''} />
              Refresh
            </Button>
          </div>
        </div>
        {error && (
          <div style={{ marginTop: 'var(--space-4)', padding: 'var(--space-3) var(--space-4)', backgroundColor: 'var(--danger-subtle)', border: '1px solid rgba(239, 68, 68, 0.3)', borderRadius: 'var(--radius-md)', color: 'var(--danger)', display: 'flex', alignItems: 'center', gap: 'var(--space-2)', fontSize: 'var(--text-sm)' }}>
            <AlertTriangle style={{ width: 16, height: 16, flexShrink: 0 }} />
            <span>{error}</span>
            <Button variant="ghost" size="sm" onClick={fetchOverviewData}>Retry</Button>
          </div>
        )}
      </header>

      <main className="workspace-content">
        {/* System Pulse Metrics */}
        <div className="workspace-grid" role="region" aria-label="System pulse metrics">
          {stats.map((stat) => (
            <Card key={stat.label} interactive={false} className="pio-flex pio-items-center pio-gap-4 pio-p-4">
              <div className="pio-flex-shrink-0 pio-w-11 pio-h-11 pio-rounded-md pio-flex pio-items-center pio-justify-center" style={{ backgroundColor: 'var(--primary-subtle)', color: 'var(--primary)' }}>
                {stat.icon}
              </div>
              <div className="pio-flex-1 pio-min-w-0">
                <p className="pio-text-xs pio-font-semibold pio-text-secondary pio-uppercase pio-tracking-wide pio-mb-1">{stat.label}</p>
                <p className="pio-text-2xl pio-font-bold pio-text-primary pio-font-mono pio-truncate pio-whitespace-nowrap">{stat.value}</p>
              </div>
              <div className="pio-flex pio-items-center pio-gap-1 pio-text-xs pio-font-medium">
                {stat.trend === 'up' && <span style={{ color: 'var(--success)' }}>▲</span>}
                {stat.trend === 'down' && <span style={{ color: 'var(--danger)' }}>▼</span>}
                {stat.trend === 'neutral' && <span style={{ color: 'var(--text-muted)' }}>●</span>}
              </div>
            </Card>
          ))}
        </div>

        {/* System Health Detail */}
        <section aria-labelledby="health-title" style={{ marginBottom: 'var(--space-6)' }}>
          <div style={{ display: 'flex', alignItems: 'center', justifyContent: 'space-between', marginBottom: 'var(--space-4)' }}>
            <h2 id="health-title" style={{ fontSize: 'var(--text-lg)', fontWeight: 600, color: 'var(--text-primary)' }}>Core Connectivity</h2>
            <span className={`status-indicator ${getHealthStatusClass(health?.status)}`}>
              <span className="status-indicator__dot" style={{ backgroundColor: 'currentColor' }} />
              {getHealthLabel(health?.status)}
            </span>
          </div>
          <div className="workspace-grid two-column">
            <Card className="pio-flex pio-flex-col pio-gap-2">
              <h3 className="pio-text-sm pio-font-semibold pio-text-secondary pio-mb-3">Environment</h3>
              <div className="pio-flex pio-flex-col pio-gap-2">
                <div className="pio-flex pio-items-center pio-justify-between">
                  <span className="pio-text-secondary">Status</span>
                  <span className="pio-font-mono pio-font-medium">{health?.status || '—'}</span>
                </div>
                <div className="pio-flex pio-items-center pio-justify-between">
                  <span className="pio-text-secondary">Environment</span>
                  <span className="pio-font-mono">{health?.environment || '—'}</span>
                </div>
                <div className="pio-flex pio-items-center pio-justify-between">
                  <span className="pio-text-secondary">Version</span>
                  <span className="pio-font-mono">{health?.version || '—'}</span>
                </div>
                {health?.timestamp && (
                  <div className="pio-flex pio-items-center pio-justify-between pio-text-xs pio-text-muted">
                    <span>Last Check</span>
                    <span>{new Date(health.timestamp).toLocaleString()}</span>
                  </div>
                )}
              </div>
            </Card>
            <Card className="pio-flex pio-flex-col pio-gap-3">
              <h3 className="pio-text-sm pio-font-semibold pio-text-secondary pio-mb-3">Resource Indicators</h3>
              <div className="pio-flex pio-flex-col pio-gap-3">
                <div>
                  <div className="pio-flex pio-items-center pio-justify-between pio-mb-1">
                    <span className="pio-text-xs pio-text-secondary">Memory Facts</span>
                    <span className="pio-text-xs pio-font-mono pio-font-medium">{memoryStats?.semantic || 0}</span>
                  </div>
                  <Progress value={Math.min((memoryStats?.semantic || 0) / 1000 * 100, 100)} size="sm" variant="default" />
                </div>
                <div>
                  <div className="pio-flex pio-items-center pio-justify-between pio-mb-1">
                    <span className="pio-text-xs pio-text-secondary">Working Memory</span>
                    <span className="pio-text-xs pio-font-mono pio-font-medium">{memoryStats?.working || 0}</span>
                  </div>
                  <Progress value={Math.min((memoryStats?.working || 0) / 100 * 100, 100)} size="sm" variant="default" />
                </div>
                <div>
                  <div className="pio-flex pio-items-center pio-justify-between pio-mb-1">
                    <span className="pio-text-xs pio-text-secondary">Procedural Skills</span>
                    <span className="pio-text-xs pio-font-mono pio-font-medium">{memoryStats?.procedural || 0}</span>
                  </div>
                  <Progress value={Math.min((memoryStats?.procedural || 0) / 50 * 100, 100)} size="sm" variant="success" />
                </div>
              </div>
            </Card>
          </div>
        </section>

        {/* Pending Approvals & Recent Workflows */}
        <div className="workspace-grid two-column" style={{ marginBottom: 'var(--space-6)' }}>
          {/* Pending Approvals */}
          <section aria-labelledby="approvals-title">
            <div className="pio-flex pio-items-center pio-justify-between pio-mb-4">
              <h2 id="approvals-title" className="pio-text-lg pio-font-semibold pio-text-primary pio-flex pio-items-center pio-gap-2">
                <ShieldAlert style={{ width: 20, height: 20, color: 'var(--warning)' }} /> Pending Approvals
              </h2>
              <Badge variant="warning" size="sm">{pendingApprovals.length}</Badge>
            </div>
            {pendingApprovals.length === 0 ? (
              <Card className="pio-text-center pio-py-8 pio-px-4 pio-text-muted">
                No pending approvals. All consequential actions are current.
              </Card>
            ) : (
              <Card className="pio-overflow-hidden">
                <div className="pio-flex pio-flex-col">
                  {pendingApprovals.slice(0, 5).map((approval, idx) => (
                    <div key={approval.id} className="pio-flex pio-items-center pio-justify-between pio-gap-3 pio-px-4 pio-py-3" style={{ borderBottom: idx < 4 ? '1px solid var(--border-subtle)' : 'none' }}>
                      <div className="pio-flex-1 pio-min-w-0">
                        <p className="pio-font-semibold pio-text-sm pio-text-primary pio-truncate pio-whitespace-nowrap">
                          {approval.capability_id || 'Consequential Operation'}
                        </p>
                        <p className="pio-text-xs pio-text-muted pio-font-mono">
                          {approval.input_data ? JSON.stringify(approval.input_data).slice(0, 60) + '...' : 'No input data'}
                        </p>
                      </div>
                      <div className="pio-flex pio-items-center pio-gap-2 pio-flex-shrink-0">
                        <Badge variant="warning" size="sm">Awaiting</Badge>
                        <span className="pio-text-xs pio-text-muted pio-font-mono">
                          {approval.id.slice(0, 12)}...
                        </span>
                      </div>
                    </div>
                  ))}
                </div>
              </Card>
            )}
          </section>

          {/* Recent Workflows */}
          <section aria-labelledby="workflows-title">
            <div className="pio-flex pio-items-center pio-justify-between pio-mb-4">
              <h2 id="workflows-title" className="pio-text-lg pio-font-semibold pio-text-primary pio-flex pio-items-center pio-gap-2">
                <GitBranch style={{ width: 20, height: 20, color: 'var(--primary)' }} /> Recent Workflows
              </h2>
              <Badge variant="neutral" size="sm">{recentWorkflows.length}</Badge>
            </div>
            {recentWorkflows.length === 0 ? (
              <Card className="pio-text-center pio-py-8 pio-px-4 pio-text-muted">
                No recent workflow executions.
              </Card>
            ) : (
              <Card className="pio-overflow-hidden">
                <div className="pio-flex pio-flex-col">
                  {recentWorkflows.slice(0, 5).map((workflow, idx) => {
                    const statusColors: Record<string, string> = {
                      completed: 'var(--success)',
                      succeeded: 'var(--success)',
                      running: 'var(--primary)',
                      pending: 'var(--warning)',
                      failed: 'var(--danger)',
                      cancelled: 'var(--text-muted)',
                    };
                    return (
                      <div key={workflow.id} className="pio-flex pio-items-center pio-justify-between pio-gap-3 pio-px-4 pio-py-3" style={{ borderBottom: idx < 4 ? '1px solid var(--border-subtle)' : 'none' }}>
                        <div className="pio-flex-1 pio-min-w-0">
                          <p className="pio-font-semibold pio-text-sm pio-text-primary pio-truncate pio-whitespace-nowrap">
                            {workflow.name}
                          </p>
                          <p className="pio-text-xs pio-text-muted pio-font-mono">
                            {workflow.task_id || 'Unbound'} • {new Date(workflow.created_at).toLocaleString()}
                          </p>
                        </div>
                        <span className="pio-text-xs pio-font-semibold pio-capitalize" style={{ color: statusColors[workflow.status] || 'var(--text-secondary)' }}>
                          {workflow.status}
                        </span>
                      </div>
                    );
                  })}
                </div>
              </Card>
            )}
          </section>
        </div>

        {/* Quick Actions */}
        <section aria-labelledby="actions-title" style={{ marginBottom: 'var(--space-6)' }}>
          <h2 id="actions-title" style={{ fontSize: 'var(--text-lg)', fontWeight: 600, color: 'var(--text-primary)', marginBottom: 'var(--space-4)' }}>Quick Actions</h2>
          <div style={{ display: 'flex', flexWrap: 'wrap', gap: 'var(--space-3)' }}>
            <Button variant="primary" onClick={() => { /* Navigation handled by parent */ }} disabled={!isBackendReachable}>
              <GitBranch style={{ width: 18, height: 18, marginRight: 'var(--space-2)' }} />
              Start Workflow
            </Button>
            <Button variant="secondary" onClick={() => { /* Navigation handled by parent */ }}>
              <ShieldAlert style={{ width: 18, height: 18, marginRight: 'var(--space-2)' }} />
              Review Approvals
            </Button>
            <Button variant="secondary" onClick={() => { /* Navigation handled by parent */ }}>
              <Database style={{ width: 18, height: 18, marginRight: 'var(--space-2)' }} />
              Inspect Memory
            </Button>
            <Button variant="ghost" onClick={() => { /* Navigation handled by parent */ }}>
              <Cpu style={{ width: 18, height: 18, marginRight: 'var(--space-2)' }} />
              System Diagnostics
            </Button>
          </div>
        </section>
      </main>
    </div>
  );
};