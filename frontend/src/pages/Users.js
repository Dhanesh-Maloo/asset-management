import React, { useState, useEffect } from 'react';
import { useSubmitGuard } from '../lib/useSubmitGuard';
import axios from 'axios';
import { useAuth } from '../contexts/AuthContext';
import DashboardLayout from '../components/DashboardLayout';
import { Card, CardContent, CardHeader, CardTitle } from '../components/ui/card';
import { Button } from '../components/ui/button';
import { Input } from '../components/ui/input';
import { Badge } from '../components/ui/badge';
import { Dialog, DialogContent, DialogDescription, DialogHeader, DialogTitle, DialogFooter } from '../components/ui/dialog';
import { Select, SelectContent, SelectItem, SelectTrigger, SelectValue } from '../components/ui/select';
import { Label } from '../components/ui/label';
import { Table, TableBody, TableCell, TableHead, TableHeader, TableRow } from '../components/ui/table';
import { Users as UsersIcon, Plus, Trash2, Mail, Copy, Check, Package, KeyRound, Upload, UserMinus, AlertTriangle, RefreshCw, AtSign } from 'lucide-react';
import { toast } from 'sonner';
import { EmployeeAssetsDialog } from '../components/EmployeeAssetsDialog';
import { OffboardDialog } from '../components/OffboardDialog';

const BACKEND_URL = process.env.REACT_APP_BACKEND_URL;
const API = `${BACKEND_URL}/api`;

const Users = () => {
  const { user } = useAuth();
  const [users, setUsers] = useState([]);
  const [tenants, setTenants] = useState([]);
  const [groups, setGroups] = useState([]);
  const [pendingInvites, setPendingInvites] = useState([]);
  const [loading, setLoading] = useState(true);
  const [dialogOpen, setDialogOpen] = useState(false);
  const [deleteDialogOpen, setDeleteDialogOpen] = useState(false);
  const [userToDelete, setUserToDelete] = useState(null);
  const [inviteDialogOpen, setInviteDialogOpen] = useState(false);
  const [inviteForm, setInviteForm] = useState({ email: '', role: 'employee' });
  const [inviteResult, setInviteResult] = useState(null);
  const [inviteSending, setInviteSending] = useState(false);
  const [copiedLink, setCopiedLink] = useState(false);
  const [assetCounts, setAssetCounts] = useState({});
  const [assetsFor, setAssetsFor] = useState(null);
  const [offboardFor, setOffboardFor] = useState(null);

  const [importDialogOpen, setImportDialogOpen] = useState(false);
  const [importFile, setImportFile] = useState(null);
  const [importTenantId, setImportTenantId] = useState('');
  const [importing, setImporting] = useState(false);
  const [importResult, setImportResult] = useState(null);

  const [emailFor, setEmailFor] = useState(null);
  const [newEmail, setNewEmail] = useState('');
  const [emailSaving, setEmailSaving] = useState(false);

  const [passwordFor, setPasswordFor] = useState(null);
  const [newPassword, setNewPassword] = useState('');
  const [confirmPassword, setConfirmPassword] = useState('');
  const [passwordSaving, setPasswordSaving] = useState(false);
  const [resetLink, setResetLink] = useState('');

  const [formData, setFormData] = useState({
    email: '',
    password: '',
    first_name: '',
    last_name: '',
    employee_id: '',
    role: 'employee',
    tenant_id: '',
    group_id: ''
  });

  useEffect(() => {
    fetchData();
  // eslint-disable-next-line react-hooks/exhaustive-deps
  }, []);

  const fetchData = async () => {
    try {
      const usersRes = await axios.get(`${API}/users`);
      setUsers(usersRes.data);

      const groupsRes = await axios.get(`${API}/groups`);
      setGroups(groupsRes.data);

      if (user.role === 'super_admin') {
        const tenantsRes = await axios.get(`${API}/tenants`);
        setTenants(tenantsRes.data);
      }

      try {
        const countsRes = await axios.get(`${API}/users/assets-summary`);
        setAssetCounts(countsRes.data);
      } catch {
        // counts are optional; the list still works without them
      }

      try {
        const invitesRes = await axios.get(`${API}/auth/invites`);
        setPendingInvites(invitesRes.data);
      } catch {
        // silently fail if endpoint not accessible
      }
    } catch (error) {
      console.error('Failed to fetch data', error);
      toast.error('Failed to load users');
    } finally {
      setLoading(false);
    }
  };

  const [handleCreate, handleCreateBusy] = useSubmitGuard(async (e) => {
    e.preventDefault();
    try {
      const payload = {
        ...formData,
        tenant_id: user.role === 'super_admin' ? formData.tenant_id : user.tenant_id,
        group_id: formData.group_id || null,
        password: formData.password || null,
      };
      const res = await axios.post(`${API}/users`, payload);
      toast.success(res.data.has_password
        ? 'Employee added successfully'
        : 'Employee added without a password. Use the Password button to set one or send a reset link.');
      setDialogOpen(false);
      setFormData({ email: '', password: '', first_name: '', last_name: '', employee_id: '', role: 'employee', tenant_id: '', group_id: '' });
      fetchData();
    } catch (error) {
      toast.error(error.response?.data?.detail || 'Failed to add employee');
    }
  });

  const [resendingId, setResendingId] = useState(null);

  const [handleResendInvite, handleResendInviteBusy] = useSubmitGuard(async (inv) => {
    setResendingId(inv.id);
    try {
      const res = await axios.post(`${API}/auth/invites/${inv.id}/resend`);
      if (res.data.email_sent) {
        toast.success(`Invitation email sent to ${inv.email}`);
      } else {
        toast.error('The email could not be sent. Copy the invite link and share it manually.');
        navigator.clipboard?.writeText(res.data.invite_link);
      }
    } catch (error) {
      toast.error(error.response?.data?.detail || 'Failed to resend invitation');
    } finally {
      setResendingId(null);
    }
  });

  const [handleInvite, handleInviteBusy] = useSubmitGuard(async (e) => {
    e.preventDefault();
    setInviteSending(true);
    try {
      const res = await axios.post(`${API}/auth/invite`, inviteForm);
      setInviteResult(res.data);
      if (res.data.email_sent === false) {
        toast.warning('Invitation created, but the email could not be sent. Share the link manually.');
      } else {
        toast.success('Invitation created!');
      }
      fetchData();
    } catch (error) {
      toast.error(error.response?.data?.detail || 'Failed to send invitation');
    } finally {
      setInviteSending(false);
    }
  });

  const [handleImport, handleImportBusy] = useSubmitGuard(async () => {
    if (!importFile) { toast.error('Please select a file'); return; }
    if (user.role === 'super_admin' && !importTenantId) { toast.error('Please select a tenant'); return; }
    setImporting(true);
    setImportResult(null);
    try {
      const body = new FormData();
      body.append('file', importFile);
      const res = await axios.post(`${API}/users/import`, body, {
        params: user.role === 'super_admin' ? { tenant_id: importTenantId } : undefined,
      });
      setImportResult(res.data);
      if (res.data.created > 0) toast.success(`${res.data.created} employee(s) imported`);
      fetchData();
    } catch (error) {
      toast.error(error.response?.data?.detail || 'Import failed');
    } finally {
      setImporting(false);
    }
  });

  const downloadImportTemplate = async () => {
    try {
      const res = await axios.get(`${API}/users/import/template`, { responseType: 'blob' });
      const url = URL.createObjectURL(new Blob([res.data], { type: 'text/csv' }));
      const a = document.createElement('a');
      a.href = url; a.download = 'employee_import_template.csv'; a.click();
      URL.revokeObjectURL(url);
    } catch {
      toast.error('Failed to download template');
    }
  };

  const openPasswordDialog = (u) => {
    setPasswordFor(u);
    setNewPassword('');
    setConfirmPassword('');
    setResetLink('');
  };

  const closePasswordDialog = () => {
    setPasswordFor(null);
    setNewPassword('');
    setConfirmPassword('');
    setResetLink('');
  };

  const [handleSetPassword, handleSetPasswordBusy] = useSubmitGuard(async (e) => {
    e.preventDefault();
    if (newPassword !== confirmPassword) { toast.error('Passwords do not match'); return; }
    setPasswordSaving(true);
    try {
      await axios.put(`${API}/users/${passwordFor.id}/password`, { new_password: newPassword });
      toast.success(`Password updated for ${passwordFor.name}`);
      closePasswordDialog();
      fetchData();
    } catch (error) {
      toast.error(error.response?.data?.detail || 'Failed to update password');
    } finally {
      setPasswordSaving(false);
    }
  });

  const [handleSendResetLink, handleSendResetLinkBusy] = useSubmitGuard(async () => {
    setPasswordSaving(true);
    try {
      const res = await axios.post(`${API}/users/${passwordFor.id}/password-reset-link`);
      setResetLink(res.data.reset_link);
      if (res.data.email_sent) toast.success('Reset link emailed');
      else toast.warning('Email could not be sent. Share the link manually.');
    } catch (error) {
      toast.error(error.response?.data?.detail || 'Failed to create reset link');
    } finally {
      setPasswordSaving(false);
    }
  });

  const openEmailDialog = (u) => {
    setEmailFor(u);
    setNewEmail(u.email || '');
  };

  const closeEmailDialog = () => {
    setEmailFor(null);
    setNewEmail('');
  };

  const [handleChangeEmail, handleChangeEmailBusy] = useSubmitGuard(async (e) => {
    e.preventDefault();
    const trimmed = newEmail.trim();
    if (trimmed === emailFor.email) { toast.error("This is already the user's email address"); return; }
    setEmailSaving(true);
    try {
      await axios.put(`${API}/users/${emailFor.id}/email`, { email: trimmed });
      toast.success(`Email updated to ${trimmed}`);
      if (emailFor.id === user.id) {
        toast.info('That was your own account. Sign in with the new address next time.');
      }
      closeEmailDialog();
      fetchData();
    } catch (error) {
      toast.error(error.response?.data?.detail || 'Failed to update email');
    } finally {
      setEmailSaving(false);
    }
  });

  // Same rule the backend applies: admins manage their own account and any non-admin in their tenant
  const canManageAccount = (u) => {
    if (user.role === 'super_admin') return true;
    if (user.role !== 'tenant_admin') return false;
    return u.id === user.id || (u.role !== 'tenant_admin' && u.role !== 'super_admin');
  };

  const copyInviteLink = () => {
    if (!inviteResult?.invite_link) return;
    navigator.clipboard.writeText(inviteResult.invite_link);
    setCopiedLink(true);
    setTimeout(() => setCopiedLink(false), 2000);
    toast.success('Link copied to clipboard');
  };

  const openDeleteUser = (u) => {
    setUserToDelete(u);
    setDeleteDialogOpen(true);
  };

  const [handleDeleteUser, handleDeleteUserBusy] = useSubmitGuard(async () => {
    try {
      await axios.delete(`${API}/users/${userToDelete.id}`);
      toast.success(`Employee "${userToDelete.name}" deleted`);
      setDeleteDialogOpen(false);
      setUserToDelete(null);
      fetchData();
    } catch (error) {
      toast.error(error.response?.data?.detail || 'Failed to delete employee');
    }
  });

  // Managers can take assets back from anyone in their tenant except admins (only a super admin offboards those)
  const canOffboard = (u) => {
    if (user.id === u.id || u.status === 'inactive') return false;
    if (user.role === 'super_admin') return true;
    if (!['tenant_admin', 'asset_manager'].includes(user.role)) return false;
    return u.role !== 'tenant_admin' && u.role !== 'super_admin';
  };

  const canDeleteUser = (u) => {
    if (user.id === u.id) return false;
    if (user.role === 'super_admin') return true;
    if (user.role === 'tenant_admin' && u.role !== 'tenant_admin' && u.role !== 'super_admin') return true;
    return false;
  };

  const getRoleBadge = (role) => {
    const config = {
      super_admin: 'bg-violet-500/10 text-violet-700 dark:text-violet-400 border-violet-500/20',
      tenant_admin: 'bg-blue-500/10 text-blue-700 dark:text-blue-400 border-blue-500/20',
      asset_manager: 'bg-emerald-500/10 text-emerald-700 dark:text-emerald-400 border-emerald-500/20',
      helpdesk_agent: 'bg-amber-500/10 text-amber-700 dark:text-amber-400 border-amber-500/20',
      employee: 'bg-slate-500/10 text-slate-600 dark:text-slate-400 border-slate-500/20'
    };
    return <Badge className={config[role]}>{role.replace('_', ' ').toUpperCase()}</Badge>;
  };

  return (
    <DashboardLayout>
      <div className="p-6 md:p-8 max-w-7xl mx-auto animate-fade-in" data-testid="users-page">
        <div className="mb-8 flex flex-wrap items-center justify-between gap-4">
          <div>
            <h1 className="text-2xl md:text-3xl font-bold font-heading tracking-tight mb-1">
              Employee Management
            </h1>
            <p className="text-sm text-muted-foreground">
              Manage employee records and permissions
            </p>
          </div>
          <div className="flex gap-2">
            <Button variant="outline" onClick={() => { setImportFile(null); setImportResult(null); setImportDialogOpen(true); }} data-testid="import-users-btn">
              <Upload className="h-4 w-4 mr-2" />
              Import Employees
            </Button>
            <Button variant="outline" onClick={() => { setInviteForm({ email: '', role: 'employee' }); setInviteResult(null); setInviteDialogOpen(true); }}>
              <Mail className="h-4 w-4 mr-2" />
              Invite Employee
            </Button>
            <Button onClick={() => setDialogOpen(true)} data-testid="create-user-btn">
              <Plus className="h-4 w-4 mr-2" />
              Add Employee
            </Button>
          </div>
        </div>

        <Card>
          <CardHeader>
            <CardTitle>All Employees</CardTitle>
          </CardHeader>
          <CardContent>
            {loading ? (
              <div className="space-y-3">
                {[...Array(5)].map((_, i) => (
                  <div key={i} className="h-16 shimmer rounded-md"></div>
                ))}
              </div>
            ) : users.length === 0 ? (
              <div className="text-center py-12">
                <UsersIcon className="h-16 w-16 mx-auto text-muted-foreground mb-4" />
                <p className="text-muted-foreground">No employees found</p>
              </div>
            ) : (
              <div className="overflow-x-auto">
                <Table>
                  <TableHeader>
                    <TableRow>
                      <TableHead>Employee ID</TableHead>
                      <TableHead>Name</TableHead>
                      <TableHead>Email</TableHead>
                      <TableHead>Role</TableHead>
                      <TableHead>Assets</TableHead>
                      {user.role === 'super_admin' && <TableHead>Tenant</TableHead>}
                      <TableHead>Status</TableHead>
                      <TableHead>Created</TableHead>
                      <TableHead>Actions</TableHead>
                    </TableRow>
                  </TableHeader>
                  <TableBody>
                    {users.map((u) => (
                      <TableRow key={u.id} data-testid={`user-row-${u.id}`}>
                        <TableCell className="text-sm text-muted-foreground">{u.employee_id || '-'}</TableCell>
                        <TableCell className="font-medium">{u.name}</TableCell>
                        <TableCell>{u.email}</TableCell>
                        <TableCell>{getRoleBadge(u.role)}</TableCell>
                        <TableCell>
                          <Button size="sm" variant="ghost" className="h-8" onClick={() => setAssetsFor(u)} data-testid={`view-assets-btn-${u.id}`}>
                            <Package className="h-3.5 w-3.5 mr-1.5" />
                            {assetCounts[u.id] || 0}
                          </Button>
                        </TableCell>
                        {user.role === 'super_admin' && (
                          <TableCell>
                            {tenants.find(t => t.id === u.tenant_id)?.name || 'N/A'}
                          </TableCell>
                        )}
                        <TableCell>
                          <Badge variant="outline" className={`gap-1.5 font-medium ${u.status === 'inactive' ? 'bg-muted text-muted-foreground border-border' : 'bg-emerald-500/10 text-emerald-700 dark:text-emerald-400 border-emerald-500/20'}`}>
                            <span className="h-1.5 w-1.5 rounded-full bg-current" />
                            {u.status}
                          </Badge>
                          {!u.has_password && (
                            <Badge variant="outline" className="ml-1.5 bg-amber-500/10 text-amber-700 dark:text-amber-400 border-amber-500/20 font-medium">
                              No password
                            </Badge>
                          )}
                        </TableCell>
                        <TableCell className="text-sm text-muted-foreground">
                          {new Date(u.created_at).toLocaleDateString()}
                        </TableCell>
                        <TableCell className="whitespace-nowrap">
                          {canManageAccount(u) && (
                            <Button size="sm" variant="ghost" className="h-8 text-muted-foreground" onClick={() => openEmailDialog(u)} data-testid={`email-btn-${u.id}`}>
                              <AtSign className="h-3.5 w-3.5 mr-1.5" />
                              Email
                            </Button>
                          )}
                          {canManageAccount(u) && (
                            <Button size="sm" variant="ghost" className="h-8 text-muted-foreground" onClick={() => openPasswordDialog(u)} data-testid={`password-btn-${u.id}`}>
                              <KeyRound className="h-3.5 w-3.5 mr-1.5" />
                              Password
                            </Button>
                          )}
                          {canOffboard(u) && (
                            <Button size="sm" variant="ghost" className="h-8 text-muted-foreground" onClick={() => setOffboardFor(u)} data-testid={`offboard-btn-${u.id}`}>
                              <UserMinus className="h-3.5 w-3.5 mr-1.5" />
                              Offboard
                            </Button>
                          )}
                          {canDeleteUser(u) && (
                            <Button size="sm" variant="ghost" className="h-8 text-muted-foreground hover:text-destructive hover:bg-destructive/10" onClick={() => openDeleteUser(u)} data-testid={`delete-user-btn-${u.id}`}>
                              <Trash2 className="h-3.5 w-3.5 mr-1.5" />
                              Delete
                            </Button>
                          )}
                        </TableCell>
                      </TableRow>
                    ))}
                  </TableBody>
                </Table>
              </div>
            )}
          </CardContent>
        </Card>

        {/* Pending Invitations */}
        {pendingInvites.length > 0 && (
          <Card className="mt-6">
            <CardHeader>
              <CardTitle className="text-base flex items-center gap-2">
                <Mail className="h-4 w-4 text-blue-500" />
                Pending Invitations ({pendingInvites.length})
              </CardTitle>
            </CardHeader>
            <CardContent>
              <div className="overflow-x-auto">
                <Table>
                  <TableHeader>
                    <TableRow>
                      <TableHead>Email</TableHead>
                      <TableHead>Role</TableHead>
                      <TableHead>Expires At</TableHead>
                      <TableHead className="text-right">Actions</TableHead>
                    </TableRow>
                  </TableHeader>
                  <TableBody>
                    {pendingInvites.map((inv) => (
                      <TableRow key={inv.id}>
                        <TableCell>{inv.email}</TableCell>
                        <TableCell>{getRoleBadge(inv.role)}</TableCell>
                        <TableCell className="text-sm text-muted-foreground">
                          {new Date(inv.expires_at).toLocaleDateString()}
                        </TableCell>
                        <TableCell className="text-right">
                          <Button size="sm" variant="outline" disabled={(resendingId === inv.id) || handleResendInviteBusy} onClick={() => handleResendInvite(inv)}>
                            <RefreshCw className={`h-3.5 w-3.5 mr-1.5 ${resendingId === inv.id ? 'animate-spin' : ''}`} />
                            Resend
                          </Button>
                        </TableCell>
                      </TableRow>
                    ))}
                  </TableBody>
                </Table>
              </div>
            </CardContent>
          </Card>
        )}
      </div>

      <EmployeeAssetsDialog employee={assetsFor} onClose={() => setAssetsFor(null)} />
      <OffboardDialog
        employee={offboardFor}
        canDeactivate={['super_admin', 'tenant_admin'].includes(user.role)}
        onClose={() => setOffboardFor(null)}
        onDone={fetchData}
      />

      {/* Invite User Dialog */}
      <Dialog open={inviteDialogOpen} onOpenChange={(open) => { setInviteDialogOpen(open); if (!open) { setInviteResult(null); } }}>
        <DialogContent className="max-w-md">
          <DialogHeader>
            <DialogTitle>Invite Employee</DialogTitle>
            <DialogDescription>Send an email invitation to join the system</DialogDescription>
          </DialogHeader>
          {inviteResult ? (
            <div className="space-y-4 py-2">
              {inviteResult.email_sent === false ? (
                <div className="flex items-start gap-2 text-amber-800 dark:text-amber-300 bg-amber-500/10 border border-amber-500/30 rounded-lg px-4 py-3 text-sm font-medium">
                  <AlertTriangle className="h-4 w-4 flex-shrink-0 mt-0.5" />
                  <span>Invitation created, but the email could not be sent. Copy the link below and share it with the employee yourself, or use Resend in Pending Invitations.</span>
                </div>
              ) : (
                <div className="flex items-center gap-2 text-emerald-700 dark:text-emerald-400 bg-emerald-500/10 border border-emerald-500/20 rounded-lg px-4 py-3 text-sm font-medium">
                  <Check className="h-4 w-4 flex-shrink-0" />
                  Invitation email sent to {inviteForm.email}
                </div>
              )}
              <div>
                <Label className="mb-1 block text-sm">Invite Link (share this with the user)</Label>
                <div className="flex gap-2">
                  <input
                    readOnly
                    value={inviteResult.invite_link}
                    className="flex-1 border border-slate-300 rounded-lg px-3 py-2 text-xs bg-muted/50 font-mono truncate"
                  />
                  <Button size="sm" variant="outline" onClick={copyInviteLink}>
                    {copiedLink ? <Check className="h-4 w-4 text-emerald-600 dark:text-emerald-400" /> : <Copy className="h-4 w-4" />}
                  </Button>
                </div>
                <p className="text-xs text-slate-400 mt-1">Link expires in 7 days</p>
              </div>
              <DialogFooter>
                <Button onClick={() => { setInviteDialogOpen(false); setInviteResult(null); }}>Done</Button>
              </DialogFooter>
            </div>
          ) : (
            <form onSubmit={handleInvite} className="space-y-4">
              <div>
                <Label htmlFor="invite-email">Email Address</Label>
                <Input
                  id="invite-email"
                  type="email"
                  placeholder="user@example.com"
                  value={inviteForm.email}
                  onChange={(e) => setInviteForm({ ...inviteForm, email: e.target.value })}
                  required
                />
              </div>
              <div>
                <Label htmlFor="invite-role">Role</Label>
                <Select value={inviteForm.role} onValueChange={(val) => setInviteForm({ ...inviteForm, role: val })}>
                  <SelectTrigger id="invite-role">
                    <SelectValue />
                  </SelectTrigger>
                  <SelectContent>
                    <SelectItem value="employee">Employee</SelectItem>
                    <SelectItem value="helpdesk_agent">Helpdesk Agent</SelectItem>
                    <SelectItem value="asset_manager">Asset Manager</SelectItem>
                    <SelectItem value="tenant_admin">Tenant Admin</SelectItem>
                  </SelectContent>
                </Select>
              </div>
              <DialogFooter>
                <Button type="button" variant="outline" onClick={() => setInviteDialogOpen(false)}>Cancel</Button>
                <Button type="submit" disabled={(inviteSending) || handleInviteBusy}>
                  <Mail className="h-4 w-4 mr-2" />
                  {inviteSending ? 'Sending...' : 'Send Invite'}
                </Button>
              </DialogFooter>
            </form>
          )}
        </DialogContent>
      </Dialog>

      {/* Import Employees Dialog */}
      <Dialog open={importDialogOpen} onOpenChange={setImportDialogOpen}>
        <DialogContent className="max-w-md" data-testid="import-users-dialog">
          <DialogHeader>
            <DialogTitle>Import Employees</DialogTitle>
            <DialogDescription>Upload a CSV or Excel file to add many employees at once</DialogDescription>
          </DialogHeader>
          <div className="space-y-4 py-2">
            <button type="button" onClick={downloadImportTemplate} className="text-sm text-primary underline hover:no-underline">
              Download CSV Template
            </button>
            <p className="text-xs text-muted-foreground">
              Columns: first_name, last_name, email (required); employee_id, role, group, password (optional).
              Rows without a password are created without one; send them a reset link afterwards.
            </p>
            {user.role === 'super_admin' && (
              <div>
                <Label>Tenant</Label>
                <Select value={importTenantId} onValueChange={setImportTenantId}>
                  <SelectTrigger><SelectValue placeholder="Select tenant" /></SelectTrigger>
                  <SelectContent>
                    {tenants.map(t => (<SelectItem key={t.id} value={t.id}>{t.name}</SelectItem>))}
                  </SelectContent>
                </Select>
              </div>
            )}
            <div>
              <Label>Select File (.csv or .xlsx)</Label>
              <input
                type="file"
                accept=".csv,.xlsx"
                className="mt-1 block w-full text-sm text-slate-600 file:mr-3 file:py-1.5 file:px-3 file:rounded-lg file:border-0 file:text-sm file:font-medium file:bg-primary file:text-white hover:file:bg-primary/90"
                onChange={(e) => { setImportFile(e.target.files[0] || null); setImportResult(null); }}
                data-testid="import-users-file"
              />
            </div>
            {importResult && (
              <div className={`p-3 rounded-lg text-sm ${importResult.created > 0 ? 'bg-green-50 border border-green-200' : 'bg-slate-50 border border-slate-200'}`}>
                <p className="font-semibold text-green-700 dark:text-green-400">{importResult.created} employee(s) imported</p>
                {importResult.skipped > 0 && <p className="text-slate-600 mt-1">{importResult.skipped} row(s) skipped</p>}
                {importResult.errors?.length > 0 && (
                  <ul className="mt-2 space-y-0.5 max-h-40 overflow-y-auto">
                    {importResult.errors.map((err, i) => (<li key={i} className="text-xs text-red-600 dark:text-red-400">{err}</li>))}
                  </ul>
                )}
                {importResult.warnings?.length > 0 && (
                  <ul className="mt-2 space-y-0.5 max-h-40 overflow-y-auto">
                    {importResult.warnings.map((w, i) => (<li key={i} className="text-xs text-amber-700 dark:text-amber-400">{w}</li>))}
                  </ul>
                )}
              </div>
            )}
          </div>
          <DialogFooter>
            <Button variant="outline" onClick={() => setImportDialogOpen(false)}>Close</Button>
            <Button onClick={handleImport} disabled={(importing || !importFile) || handleImportBusy} data-testid="import-users-submit">
              {importing ? 'Importing...' : 'Import'}
            </Button>
          </DialogFooter>
        </DialogContent>
      </Dialog>

      {/* Change Email Dialog */}
      <Dialog open={!!emailFor} onOpenChange={(open) => { if (!open) closeEmailDialog(); }}>
        <DialogContent className="max-w-md" data-testid="email-dialog">
          <DialogHeader>
            <DialogTitle>Change Email</DialogTitle>
            <DialogDescription>
              This is the address {emailFor?.name} signs in with.
            </DialogDescription>
          </DialogHeader>
          <form onSubmit={handleChangeEmail} className="space-y-4">
            <div>
              <Label htmlFor="current-email">Current Email</Label>
              <Input id="current-email" value={emailFor?.email || ''} readOnly disabled className="bg-muted/50" />
            </div>
            <div>
              <Label htmlFor="new-email">New Email</Label>
              <Input id="new-email" type="email" value={newEmail} onChange={(e) => setNewEmail(e.target.value)} autoComplete="off" required data-testid="new-email-input" />
            </div>
            <div className="flex gap-2 p-3 rounded-lg bg-amber-500/10 border border-amber-500/20 text-xs text-amber-800 dark:text-amber-300">
              <AlertTriangle className="h-4 w-4 shrink-0 mt-0.5" />
              <span>Their password stays the same, but they must sign in with the new address. Any password reset link already sent to the old address will stop working.</span>
            </div>
            <DialogFooter>
              <Button type="button" variant="outline" onClick={closeEmailDialog}>Cancel</Button>
              <Button type="submit" disabled={(emailSaving || !newEmail.trim()) || handleChangeEmailBusy} data-testid="save-email-btn">
                <AtSign className="h-4 w-4 mr-2" />
                {emailSaving ? 'Saving...' : 'Save Email'}
              </Button>
            </DialogFooter>
          </form>
        </DialogContent>
      </Dialog>

      {/* Manage Password Dialog */}
      <Dialog open={!!passwordFor} onOpenChange={(open) => { if (!open) closePasswordDialog(); }}>
        <DialogContent className="max-w-md" data-testid="password-dialog">
          <DialogHeader>
            <DialogTitle>Manage Password</DialogTitle>
            <DialogDescription>
              {passwordFor?.name} ({passwordFor?.email}){passwordFor && !passwordFor.has_password ? ' has no password yet' : ''}
            </DialogDescription>
          </DialogHeader>
          <form onSubmit={handleSetPassword} className="space-y-4">
            <div>
              <Label htmlFor="new-password">{passwordFor?.has_password ? 'New Password' : 'Set Password'}</Label>
              <Input id="new-password" type="password" value={newPassword} onChange={(e) => setNewPassword(e.target.value)} autoComplete="new-password" required data-testid="new-password-input" />
              <p className="text-xs text-muted-foreground mt-1">Min 12 characters with upper, lower and a number.</p>
            </div>
            <div>
              <Label htmlFor="confirm-password">Confirm Password</Label>
              <Input id="confirm-password" type="password" value={confirmPassword} onChange={(e) => setConfirmPassword(e.target.value)} autoComplete="new-password" required data-testid="confirm-password-input" />
            </div>
            <Button type="submit" disabled={(passwordSaving || !newPassword) || handleSetPasswordBusy} className="w-full" data-testid="save-password-btn">
              <KeyRound className="h-4 w-4 mr-2" />
              {passwordSaving ? 'Saving...' : 'Save Password'}
            </Button>
          </form>
          <div className="border-t pt-4 space-y-3">
            <p className="text-sm text-muted-foreground">Or let the employee choose their own password:</p>
            <Button type="button" variant="outline" className="w-full" onClick={handleSendResetLink} disabled={(passwordSaving) || handleSendResetLinkBusy} data-testid="send-reset-link-btn">
              <Mail className="h-4 w-4 mr-2" />
              Send Reset Link
            </Button>
            {resetLink && (
              <div className="flex gap-2">
                <input readOnly value={resetLink} className="flex-1 border border-slate-300 rounded-lg px-3 py-2 text-xs bg-muted/50 font-mono truncate" />
                <Button size="sm" variant="outline" type="button" onClick={() => { navigator.clipboard.writeText(resetLink); toast.success('Link copied to clipboard'); }}>
                  <Copy className="h-4 w-4" />
                </Button>
              </div>
            )}
          </div>
        </DialogContent>
      </Dialog>

      {/* Create User Dialog */}
      <Dialog open={dialogOpen} onOpenChange={setDialogOpen}>
        <DialogContent data-testid="create-user-dialog">
          <DialogHeader>
            <DialogTitle>Add New Employee</DialogTitle>
            <DialogDescription>Add a new employee to the system</DialogDescription>
          </DialogHeader>
          <form onSubmit={handleCreate} className="space-y-4">
            <div className="grid grid-cols-1 sm:grid-cols-2 gap-4">
              <div>
                <Label htmlFor="first-name">First Name</Label>
                <Input
                  id="first-name"
                  value={formData.first_name}
                  onChange={(e) => setFormData({ ...formData, first_name: e.target.value })}
                  required
                  maxLength={100}
                  data-testid="user-first-name-input"
                />
              </div>
              <div>
                <Label htmlFor="last-name">Last Name</Label>
                <Input
                  id="last-name"
                  value={formData.last_name}
                  onChange={(e) => setFormData({ ...formData, last_name: e.target.value })}
                  required
                  maxLength={100}
                  data-testid="user-last-name-input"
                />
              </div>
            </div>
            <div>
              <Label htmlFor="employee-id">Employee ID</Label>
              <Input
                id="employee-id"
                value={formData.employee_id}
                onChange={(e) => setFormData({ ...formData, employee_id: e.target.value })}
                placeholder="EMP-001"
                maxLength={50}
                data-testid="user-employee-id-input"
              />
            </div>
            <div>
              <Label htmlFor="email">Email</Label>
              <Input
                id="email"
                type="email"
                value={formData.email}
                onChange={(e) => setFormData({ ...formData, email: e.target.value })}
                required
                data-testid="user-email-input"
              />
            </div>
            <div>
              <Label htmlFor="password">Password (Optional)</Label>
              <Input
                id="password"
                type="password"
                value={formData.password}
                onChange={(e) => setFormData({ ...formData, password: e.target.value })}
                autoComplete="new-password"
                data-testid="user-password-input"
              />
              <p className="text-xs text-muted-foreground mt-1">
                Leave blank to set it later. Min 12 characters with upper, lower and a number.
              </p>
            </div>
            <div>
              <Label htmlFor="role">Role</Label>
              <Select value={formData.role} onValueChange={(val) => setFormData({ ...formData, role: val })}>
                <SelectTrigger data-testid="user-role-select">
                  <SelectValue />
                </SelectTrigger>
                <SelectContent>
                  {user.role === 'super_admin' && <SelectItem value="super_admin">Super Admin</SelectItem>}
                  <SelectItem value="tenant_admin">Tenant Admin</SelectItem>
                  <SelectItem value="asset_manager">Asset Manager</SelectItem>
                  <SelectItem value="helpdesk_agent">Helpdesk Agent</SelectItem>
                  <SelectItem value="employee">Employee</SelectItem>
                </SelectContent>
              </Select>
            </div>
            {user.role === 'super_admin' && (
              <div>
                <Label htmlFor="tenant">Tenant</Label>
                <Select value={formData.tenant_id} onValueChange={(val) => setFormData({ ...formData, tenant_id: val })}>
                  <SelectTrigger data-testid="user-tenant-select">
                    <SelectValue placeholder="Select tenant" />
                  </SelectTrigger>
                  <SelectContent>
                    {tenants.map(t => (
                      <SelectItem key={t.id} value={t.id}>{t.name}</SelectItem>
                    ))}
                  </SelectContent>
                </Select>
              </div>
            )}
            <div>
              <Label htmlFor="group">Group (Optional)</Label>
              <Select value={formData.group_id || "none"} onValueChange={(val) => setFormData({ ...formData, group_id: val === "none" ? "" : val })}>
                <SelectTrigger data-testid="user-group-select">
                  <SelectValue placeholder="Select group" />
                </SelectTrigger>
                <SelectContent>
                  <SelectItem value="none">None</SelectItem>
                  {groups.filter(g => g.tenant_id === (user.role === 'super_admin' ? formData.tenant_id : user.tenant_id)).map(g => (
                    <SelectItem key={g.id} value={g.id}>{g.name}</SelectItem>
                  ))}
                </SelectContent>
              </Select>
            </div>
            <DialogFooter>
              <Button type="button" variant="outline" onClick={() => setDialogOpen(false)}>Cancel</Button>
              <Button disabled={handleCreateBusy} type="submit" data-testid="submit-user-btn">Add Employee</Button>
            </DialogFooter>
          </form>
        </DialogContent>
      </Dialog>

      {/* Delete User Confirmation Dialog */}
      <Dialog open={deleteDialogOpen} onOpenChange={setDeleteDialogOpen}>
        <DialogContent data-testid="delete-user-dialog">
          <DialogHeader>
            <DialogTitle className="text-red-600 dark:text-red-400">Delete Employee</DialogTitle>
            <DialogDescription>
              Are you sure you want to delete <span className="font-semibold">{userToDelete?.name}</span> ({userToDelete?.email})? This action cannot be undone.
            </DialogDescription>
          </DialogHeader>
          <DialogFooter>
            <Button variant="outline" onClick={() => setDeleteDialogOpen(false)}>Cancel</Button>
            <Button disabled={handleDeleteUserBusy} variant="destructive" onClick={handleDeleteUser} data-testid="confirm-delete-user-btn">
              <Trash2 className="h-4 w-4 mr-2" />
              Delete Employee
            </Button>
          </DialogFooter>
        </DialogContent>
      </Dialog>
    </DashboardLayout>
  );
};

export default Users;
