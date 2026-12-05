import React, { useState, useEffect } from 'react';
import axios from 'axios';
import { useAuth } from '../contexts/AuthContext';
import DashboardLayout from '../components/DashboardLayout';
import { Card, CardContent, CardHeader, CardTitle } from '../components/ui/card';
import { toast } from 'sonner';
import { useTenant } from '../contexts/TenantContext';
import { formatMoney } from '../lib/formatMoney';
import {
  BarChart, Bar, XAxis, YAxis, CartesianGrid, Tooltip, ResponsiveContainer,
  PieChart, Pie, Cell, Legend
} from 'recharts';
import { FileBarChart, Download, AlertTriangle, Laptop, Wrench, TrendingDown, Printer, Mail } from 'lucide-react';

const BACKEND_URL = process.env.REACT_APP_BACKEND_URL;
const API = `${BACKEND_URL}/api`;

const COLORS = ['#4F46E5', '#06B6D4', '#10B981', '#F59E0B', '#EF4444', '#8B5CF6', '#EC4899'];

const Reports = () => {
  const { user } = useAuth();
  const { currency } = useTenant();
  const [loadError, setLoadError] = useState(false);
  const [activeReport, setActiveReport] = useState('assets-dept');
  const [data, setData] = useState(null);
  const [loading, setLoading] = useState(false);
  const [warrantyDays, setWarrantyDays] = useState(90);

  const reports = [
    { id: 'assets-dept', label: 'Assets by Department', icon: Laptop },
    { id: 'maintenance-costs', label: 'Maintenance Costs', icon: Wrench },
    { id: 'expiring-warranties', label: 'Expiring Warranties', icon: AlertTriangle },
    { id: 'depreciation', label: 'Asset Depreciation', icon: TrendingDown },
  ];

  useEffect(() => { fetchReport(activeReport); }, [activeReport]); // eslint-disable-line react-hooks/exhaustive-deps

  const fetchReport = async (id, days = warrantyDays) => {
    setLoading(true);
    setData(null);
    setLoadError(false);
    try {
      let url = '';
      if (id === 'assets-dept') url = `${API}/reports/assets-by-department`;
      else if (id === 'maintenance-costs') url = `${API}/reports/maintenance-costs`;
      else if (id === 'expiring-warranties') url = `${API}/reports/expiring-warranties?days=${days}`;
      else if (id === 'depreciation') url = `${API}/reports/asset-depreciation`;
      const res = await axios.get(url);
      setData(res.data);
    } catch (e) {
      setLoadError(true);
      toast.error('Failed to load report');
    } finally {
      setLoading(false);
    }
  };

  const downloadCSV = () => {
    if (!data || data.length === 0) return;
    const keys = Object.keys(data[0]);
    const csv = [keys.join(','), ...data.map(row => keys.map(k => `"${row[k] ?? ''}"`).join(','))].join('\n');
    const blob = new Blob([csv], { type: 'text/csv' });
    const url = URL.createObjectURL(blob);
    const a = document.createElement('a'); a.href = url; a.download = `${activeReport}-report.csv`; a.click();
    URL.revokeObjectURL(url);
  };

  const printReport = () => {
    window.print();
  };

  const [emailing, setEmailing] = useState(false);
  const emailSummary = async () => {
    setEmailing(true);
    try {
      const res = await axios.post(`${API}/reports/summary/send-me`);
      if (res.data.sent) toast.success('Summary emailed to you');
      else toast.error('Email is not set up on the server yet, so nothing was sent');
    } catch (e) {
      toast.error(e.response?.data?.detail || 'Failed to send summary');
    } finally {
      setEmailing(false);
    }
  };

  return (
    <DashboardLayout>
      <style>{`@media print { nav, aside, header, .print\\:hidden { display: none !important; } body { background: white; } }`}</style>
      <div className="p-6 md:p-10 max-w-7xl mx-auto">
        <div className="flex items-center justify-between mb-6">
          <div>
            <h1 className="text-2xl md:text-3xl font-bold font-heading tracking-tight mb-1">
              Reports
            </h1>
            <p className="text-sm text-muted-foreground">Advanced analytics and insights</p>
          </div>
          <div className="flex gap-2 flex-wrap justify-end">
            <button onClick={emailSummary} disabled={emailing} data-testid="email-summary-btn"
              className="flex items-center gap-2 h-9 px-3 bg-card border border-border text-sm font-medium rounded-md hover:bg-accent transition-colors disabled:opacity-50 print:hidden">
              <Mail className="h-4 w-4" /> {emailing ? 'Sending...' : 'Email me summary'}
            </button>
          {data && data.length > 0 && (<>
              <button onClick={downloadCSV}
                className="flex items-center gap-2 h-9 px-3 bg-primary text-white text-sm font-medium rounded-md hover:bg-primary-hover transition-colors">
                <Download className="h-4 w-4" /> Export CSV
              </button>
              <button onClick={printReport}
                className="flex items-center gap-2 h-9 px-3 bg-card border border-border text-sm font-medium rounded-md hover:bg-accent transition-colors print:hidden">
                <Printer className="h-4 w-4" /> Save as PDF
              </button>
          </>)}
          </div>
        </div>

        {/* Report Tabs */}
        <div className="flex gap-2 flex-wrap mb-6">
          {reports.map(r => {
            const Icon = r.icon;
            return (
              <button key={r.id} onClick={() => setActiveReport(r.id)}
                className={`flex items-center gap-2 px-3.5 py-2 rounded-md text-sm font-medium transition-colors ${activeReport === r.id ? 'bg-primary text-white shadow-sm' : 'bg-card border border-border text-muted-foreground hover:border-ring hover:text-foreground'}`}>
                <Icon className="h-4 w-4" /> {r.label}
              </button>
            );
          })}
        </div>

        {/* Warranty filter */}
        {activeReport === 'expiring-warranties' && (
          <div className="flex items-center gap-3 mb-4">
            <label className="text-sm font-medium text-slate-700">Show warranties expiring within:</label>
            {[30, 60, 90, 180].map(d => (
              <button key={d} onClick={() => { setWarrantyDays(d); fetchReport('expiring-warranties', d); }}
                className={`px-3 py-1 rounded-lg text-sm font-medium transition-colors ${warrantyDays === d ? 'bg-primary text-white' : 'bg-muted text-slate-600 hover:bg-slate-200'}`}>
                {d} days
              </button>
            ))}
          </div>
        )}

        {loading ? (
          <div className="space-y-3" aria-busy="true" aria-label="Loading report">
            {[...Array(6)].map((_, i) => <div key={i} className="h-14 shimmer rounded-md" />)}
          </div>
        ) : loadError ? (
          <Card><CardContent className="py-20 text-center">
            <p className="text-muted-foreground mb-3">Couldn't load this report.</p>
            <button onClick={() => fetchReport(activeReport)} className="text-primary hover:underline text-sm">Retry</button>
          </CardContent></Card>
        ) : !data || data.length === 0 ? (
          <Card><CardContent className="py-20 text-center">
            <FileBarChart className="h-12 w-12 mx-auto text-slate-300 mb-3" />
            <p className="text-slate-500">No data available for this report</p>
          </CardContent></Card>
        ) : (
          <>
            {/* Assets by Department */}
            {activeReport === 'assets-dept' && (
              <div className="grid grid-cols-1 lg:grid-cols-2 gap-6">
                <Card>
                  <CardHeader><CardTitle>Assets by Department</CardTitle></CardHeader>
                  <CardContent>
                    <ResponsiveContainer width="100%" height={300}>
                      <BarChart data={data} margin={{ top: 5, right: 20, bottom: 60, left: 0 }}>
                        <CartesianGrid strokeDasharray="3 3" stroke="#f1f5f9" />
                        <XAxis dataKey="department" tick={{ fontSize: 11 }} angle={-30} textAnchor="end" />
                        <YAxis tick={{ fontSize: 12 }} />
                        <Tooltip />
                        <Bar dataKey="asset_count" fill="#4F46E5" radius={[4, 4, 0, 0]} name="Assets" />
                      </BarChart>
                    </ResponsiveContainer>
                  </CardContent>
                </Card>
                <Card>
                  <CardHeader><CardTitle>Asset Value by Department</CardTitle></CardHeader>
                  <CardContent>
                    <ResponsiveContainer width="100%" height={300}>
                      <PieChart>
                        <Pie data={data.filter(d => d.total_value > 0)} dataKey="total_value" nameKey="department" cx="50%" cy="50%" outerRadius={100} label={({ department, percent }) => `${department} (${(percent * 100).toFixed(0)}%)`}>
                          {data.map((_, i) => <Cell key={i} fill={COLORS[i % COLORS.length]} />)}
                        </Pie>
                        <Tooltip formatter={v => formatMoney(v, currency)} />
                      </PieChart>
                    </ResponsiveContainer>
                  </CardContent>
                </Card>
                <Card className="lg:col-span-2">
                  <CardHeader><CardTitle>Department Cost Summary</CardTitle></CardHeader>
                  <CardContent>
                    <div className="overflow-x-auto">
                      <table className="w-full text-sm">
                        <thead><tr className="border-b">
                          <th className="text-left py-2 font-semibold text-slate-600">Department</th>
                          <th className="text-right py-2 font-semibold text-slate-600">Assets</th>
                          <th className="text-right py-2 font-semibold text-slate-600">Purchase Value</th>
                          <th className="text-right py-2 font-semibold text-slate-600">Current Value</th>
                          <th className="text-right py-2 font-semibold text-slate-600">Depreciation</th>
                          <th className="text-right py-2 font-semibold text-slate-600">AMC / year</th>
                        </tr></thead>
                        <tbody>{data.map((d, i) => (
                          <tr key={i} className="border-b border-slate-50 hover:bg-muted/50">
                            <td className="py-2">{d.department}</td>
                            <td className="py-2 text-right font-medium">{d.asset_count}</td>
                            <td className="py-2 text-right">{formatMoney(d.total_value, currency)}</td>
                            <td className="py-2 text-right text-green-700 dark:text-green-400">{formatMoney((d.current_value || 0), currency)}</td>
                            <td className="py-2 text-right text-red-600 dark:text-red-400">{formatMoney((d.depreciation || 0), currency)}</td>
                            <td className="py-2 text-right">{formatMoney((d.amc_annual_cost || 0), currency)}</td>
                          </tr>
                        ))}</tbody>
                        <tfoot><tr className="font-bold border-t-2">
                          <td className="py-2">Total</td>
                          <td className="py-2 text-right">{data.reduce((s, d) => s + d.asset_count, 0)}</td>
                          <td className="py-2 text-right">{formatMoney(data.reduce((s, d) => s + d.total_value, 0), currency)}</td>
                          <td className="py-2 text-right text-green-700 dark:text-green-400">{formatMoney(data.reduce((s, d) => s + (d.current_value || 0), 0), currency)}</td>
                          <td className="py-2 text-right text-red-600 dark:text-red-400">{formatMoney(data.reduce((s, d) => s + (d.depreciation || 0), 0), currency)}</td>
                          <td className="py-2 text-right">{formatMoney(data.reduce((s, d) => s + (d.amc_annual_cost || 0), 0), currency)}</td>
                        </tr></tfoot>
                      </table>
                    </div>
                  </CardContent>
                </Card>
              </div>
            )}

            {/* Maintenance Costs */}
            {activeReport === 'maintenance-costs' && (
              <div className="grid grid-cols-1 lg:grid-cols-2 gap-6">
                <Card className="lg:col-span-2">
                  <CardHeader><CardTitle>Monthly Maintenance Costs</CardTitle></CardHeader>
                  <CardContent>
                    <ResponsiveContainer width="100%" height={300}>
                      <BarChart data={data}>
                        <CartesianGrid strokeDasharray="3 3" stroke="#f1f5f9" />
                        <XAxis dataKey="month" tick={{ fontSize: 12 }} />
                        <YAxis tick={{ fontSize: 12 }} tickFormatter={v => formatMoney(v, currency)} />
                        <Tooltip formatter={v => formatMoney(v, currency)} />
                        <Bar dataKey="cost" fill="#10B981" radius={[4, 4, 0, 0]} name="Cost" />
                      </BarChart>
                    </ResponsiveContainer>
                  </CardContent>
                </Card>
                <Card>
                  <CardHeader><CardTitle>Cost Summary</CardTitle></CardHeader>
                  <CardContent>
                    <div className="space-y-3">
                      {data.map((d, i) => (
                        <div key={i} className="flex items-center justify-between py-2 border-b border-slate-50 last:border-0">
                          <span className="text-sm text-slate-600">{d.month}</span>
                          <span className="font-semibold">{formatMoney((d.cost || 0), currency)}</span>
                        </div>
                      ))}
                      <div className="flex items-center justify-between py-2 font-bold border-t-2">
                        <span>Total</span>
                        <span className="text-green-700 dark:text-green-400">{formatMoney(data.reduce((s, d) => s + (d.cost || 0), 0), currency)}</span>
                      </div>
                    </div>
                  </CardContent>
                </Card>
              </div>
            )}

            {/* Expiring Warranties */}
            {activeReport === 'expiring-warranties' && (
              <Card>
                <CardHeader>
                  <CardTitle className="flex items-center gap-2">
                    <AlertTriangle className="h-5 w-5 text-yellow-500" />
                    Warranties Expiring in {warrantyDays} Days
                  </CardTitle>
                </CardHeader>
                <CardContent>
                  <div className="overflow-x-auto">
                    <table className="w-full text-sm">
                      <thead><tr className="border-b bg-muted/50">
                        {['Asset Tag', 'Serial Number', 'Warranty Provider', 'Expiry Date', 'Days Left'].map(h => (
                          <th key={h} className="text-left px-4 py-3 font-semibold text-slate-600 text-xs uppercase">{h}</th>
                        ))}
                      </tr></thead>
                      <tbody className="divide-y divide-slate-100">
                        {data.map((a, i) => {
                          const daysLeft = Math.ceil((new Date(a.warranty_end_date) - new Date()) / (1000 * 60 * 60 * 24));
                          return (
                            <tr key={i} className="hover:bg-muted/50">
                              <td className="px-4 py-3 font-medium">{a.asset_tag}</td>
                              <td className="px-4 py-3 text-slate-600">{a.serial_number}</td>
                              <td className="px-4 py-3 text-slate-600">{a.warranty_provider || '—'}</td>
                              <td className="px-4 py-3">{new Date(a.warranty_end_date).toLocaleDateString()}</td>
                              <td className="px-4 py-3">
                                <span className={`px-2 py-0.5 rounded-full text-xs font-medium ${daysLeft <= 7 ? 'bg-red-500/10 text-red-700 dark:text-red-400' : daysLeft <= 30 ? 'bg-amber-500/10 text-amber-700 dark:text-amber-400' : 'bg-emerald-500/10 text-emerald-700 dark:text-emerald-400'}`}>
                                  {daysLeft} days
                                </span>
                              </td>
                            </tr>
                          );
                        })}
                      </tbody>
                    </table>
                  </div>
                </CardContent>
              </Card>
            )}

            {/* Depreciation */}
            {activeReport === 'depreciation' && Array.isArray(data) && (
              <Card>
                <CardHeader><CardTitle className="flex items-center gap-2"><TrendingDown className="h-5 w-5 text-red-500" /> Asset Depreciation Report</CardTitle></CardHeader>
                <CardContent>
                  <div className="overflow-x-auto">
                    <table className="w-full text-sm">
                      <thead><tr className="border-b bg-muted/50">
                        {['Asset Tag', 'S/N', 'Purchase Price', 'Current Value', 'Depreciation', 'Age (Years)'].map(h => (
                          <th key={h} className="text-left px-4 py-3 font-semibold text-slate-600 text-xs uppercase">{h}</th>
                        ))}
                      </tr></thead>
                      <tbody className="divide-y divide-slate-100">
                        {data.map((a, i) => (
                          <tr key={i} className="hover:bg-muted/50">
                            <td className="px-4 py-3 font-medium">{a.asset_tag}</td>
                            <td className="px-4 py-3 text-slate-600">{a.serial_number}</td>
                            <td className="px-4 py-3">{formatMoney((a.purchase_price || 0), currency)}</td>
                            <td className="px-4 py-3 font-medium text-green-700 dark:text-green-400">{formatMoney((a.current_value || 0), currency)}</td>
                            <td className="px-4 py-3 text-red-600 dark:text-red-400">{formatMoney((a.depreciation || 0), currency)}</td>
                            <td className="px-4 py-3">{a.years_old}</td>
                          </tr>
                        ))}
                      </tbody>
                      <tfoot><tr className="font-bold border-t-2">
                        <td className="px-4 py-2" colSpan={2}>Total</td>
                        <td className="px-4 py-2">{formatMoney(data.reduce((s, a) => s + (a.purchase_price || 0), 0), currency)}</td>
                        <td className="px-4 py-2 text-green-700 dark:text-green-400">{formatMoney(data.reduce((s, a) => s + (a.current_value || 0), 0), currency)}</td>
                        <td className="px-4 py-2 text-red-600 dark:text-red-400">{formatMoney(data.reduce((s, a) => s + (a.depreciation || 0), 0), currency)}</td>
                        <td></td>
                      </tr></tfoot>
                    </table>
                  </div>
                </CardContent>
              </Card>
            )}
          </>
        )}
      </div>
    </DashboardLayout>
  );
};

export default Reports;
