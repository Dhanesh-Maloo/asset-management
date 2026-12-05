import React, { useState, useEffect } from 'react';
import { useSubmitGuard } from '../lib/useSubmitGuard';
import { fetchAllPages } from '../lib/fetchAllPages';
import axios from 'axios';
import { useAuth } from '../contexts/AuthContext';
import DashboardLayout from '../components/DashboardLayout';
import { Card, CardContent, CardHeader, CardTitle } from '../components/ui/card';
import { Button } from '../components/ui/button';
import { Input } from '../components/ui/input';
import { Textarea } from '../components/ui/textarea';
import { Badge } from '../components/ui/badge';
import { Dialog, DialogContent, DialogDescription, DialogHeader, DialogTitle, DialogFooter } from '../components/ui/dialog';
import { Label } from '../components/ui/label';
import { Select, SelectContent, SelectItem, SelectTrigger, SelectValue } from '../components/ui/select';
import { Table, TableBody, TableCell, TableHead, TableHeader, TableRow } from '../components/ui/table';
import { CheckCircle, XCircle, Package as PackageIcon, UserCheck, UserCog, ArrowRight, Trash2, Download, ShoppingCart, Truck } from 'lucide-react';
import { useNavigate } from 'react-router-dom';
import { toast } from 'sonner';

const BACKEND_URL = process.env.REACT_APP_BACKEND_URL;
const API = `${BACKEND_URL}/api`;

// Show the backend's reason when it sent a plain string (e.g. 'Insufficient stock')
const errMsg = (e, fallback) => (typeof e?.response?.data?.detail === 'string' ? e.response.data.detail : fallback);

const Orders = () => {
  const { user } = useAuth();
  const navigate = useNavigate();
  const [orders, setOrders] = useState([]);
  const [products, setProducts] = useState({});
  const [users, setUsers] = useState({});
  const [loading, setLoading] = useState(true);
  const [rejectDialogOpen, setRejectDialogOpen] = useState(false);
  const [deleteDialogOpen, setDeleteDialogOpen] = useState(false);
  const [selectedOrder, setSelectedOrder] = useState(null);
  const [orderToDelete, setOrderToDelete] = useState(null);
  const [rejectionReason, setRejectionReason] = useState('');
  const [dispatchDialogOpen, setDispatchDialogOpen] = useState(false);
  const [dispatchOrder, setDispatchOrder] = useState(null);
  const [availableUnits, setAvailableUnits] = useState([]);
  const [selectedUnitId, setSelectedUnitId] = useState('');
  const [dispatching, setDispatching] = useState(false);
  const [loadingUnits, setLoadingUnits] = useState(false);
  const [dispatchLocation, setDispatchLocation] = useState('');
  const [locationOptions, setLocationOptions] = useState([]);

  useEffect(() => {
    fetchData();
  // eslint-disable-next-line react-hooks/exhaustive-deps
  }, []);

  const fetchData = async () => {
    try {
      const [allOrders, productsRes] = await Promise.all([
        fetchAllPages(axios, `${API}/orders`),
        axios.get(`${API}/products`, { params: { limit: 500 } })
      ]);

      setOrders(allOrders);
      
      const productsMap = {};
      productsRes.data.forEach(p => productsMap[p.id] = p);
      setProducts(productsMap);
      
      if (user.role !== 'employee') {
        const usersRes = await axios.get(`${API}/users`);
        const usersMap = {};
        usersRes.data.forEach(u => usersMap[u.id] = u);
        setUsers(usersMap);
      }
    } catch (error) {
      console.error('Failed to fetch data', error);
      toast.error('Failed to load orders');
    } finally {
      setLoading(false);
    }
  };

  const [handleCheckerApprove, handleCheckerApproveBusy] = useSubmitGuard(async (orderId) => {
    try {
      await axios.post(`${API}/orders/${orderId}/checker-approve`, null, {
        params: { comments: 'Checked and verified' }
      });
      toast.success('Order approved by checker');
      fetchData();
    } catch (error) {
      toast.error(errMsg(error, 'Failed to approve order'));
    }
  });

  const [handleApproverApprove, handleApproverApproveBusy] = useSubmitGuard(async (orderId) => {
    try {
      await axios.post(`${API}/orders/${orderId}/approver-approve`, null, {
        params: { comments: 'Final approval granted' }
      });
      toast.success('Order approved - Ready for fulfillment');
      fetchData();
    } catch (error) {
      toast.error(errMsg(error, 'Failed to approve order'));
    }
  });

  const [handleReject, handleRejectBusy] = useSubmitGuard(async () => {
    if (!rejectionReason.trim()) {
      toast.error('Please provide a rejection reason');
      return;
    }

    try {
      await axios.post(`${API}/orders/${selectedOrder.id}/reject`, null, {
        params: { rejection_reason: rejectionReason }
      });
      toast.success('Order rejected');
      setRejectDialogOpen(false);
      setRejectionReason('');
      fetchData();
    } catch (error) {
      toast.error(errMsg(error, 'Failed to reject order'));
    }
  });

  const openDispatchDialog = async (order) => {
    setDispatchOrder(order);
    setSelectedUnitId('');
    setDispatchLocation('');
    setDispatchDialogOpen(true);
    setLoadingUnits(true);
    try {
      const [res, locRes] = await Promise.all([
        axios.get(`${API}/orders/${order.id}/available-units`),
        axios.get(`${API}/locations`).catch(() => ({ data: [] }))
      ]);
      setAvailableUnits(res.data);
      setLocationOptions(locRes.data.map((l) => l.name).filter(Boolean));
    } catch (error) {
      toast.error(errMsg(error, 'Failed to load available units in store'));
      setAvailableUnits([]);
    } finally {
      setLoadingUnits(false);
    }
  };

  const [handleConfirmReceived, handleConfirmReceivedBusy] = useSubmitGuard(async (order) => {
    try {
      await axios.post(`${API}/orders/${order.id}/confirm-received`);
      toast.success('Marked as received');
      fetchData();
    } catch (error) {
      toast.error(error.response?.data?.detail || 'Could not confirm receipt');
    }
  });

  // Where an order is on its way: requested -> approved -> dispatched -> received
  const orderTrail = (order) => {
    const approved = ['approved', 'fulfilled'].includes(order.status);
    const dispatched = !!order.dispatched_asset_id || order.status === 'fulfilled';
    return [
      { label: 'Requested', done: true },
      { label: 'Approved', done: approved },
      { label: 'Dispatched', done: dispatched },
      { label: 'Received', done: !!order.received_at },
    ];
  };

  const [handleDispatch, handleDispatchBusy] = useSubmitGuard(async () => {
    if (!dispatchOrder) return;
    if (!dispatchLocation.trim()) {
      toast.error('Enter where this unit is being dispatched to');
      return;
    }
    setDispatching(true);
    try {
      await axios.post(`${API}/orders/${dispatchOrder.id}/dispatch`, {
        asset_id: selectedUnitId || null,
        location: dispatchLocation.trim()
      });
      toast.success(`Unit dispatched to ${dispatchLocation.trim()}`);
      setDispatchDialogOpen(false);
      setDispatchOrder(null);
      fetchData();
    } catch (error) {
      toast.error(error.response?.data?.detail || 'Failed to dispatch unit');
    } finally {
      setDispatching(false);
    }
  });

  const [handleDeleteOrder, handleDeleteOrderBusy] = useSubmitGuard(async () => {
    try {
      await axios.delete(`${API}/orders/${orderToDelete.id}`);
      toast.success('Order deleted successfully');
      setDeleteDialogOpen(false);
      setOrderToDelete(null);
      fetchData();
    } catch (error) {
      toast.error(error.response?.data?.detail || 'Failed to delete order');
    }
  });

  const handleExportCSV = async () => {
    try {
      const response = await axios.get(`${API}/orders/export/csv`, { responseType: 'blob' });
      const url = URL.createObjectURL(new Blob([response.data], { type: 'text/csv' }));
      const a = document.createElement('a');
      a.href = url;
      a.download = 'orders_export.csv';
      a.click();
      URL.revokeObjectURL(url);
    } catch (error) {
      toast.error(errMsg(error, 'Failed to export CSV'));
    }
  };

  const openRejectDialog = (order) => {
    setSelectedOrder(order);
    setRejectDialogOpen(true);
  };

  const getApprovalStageBadge = (order) => {
    if (order.status === 'rejected') {
      return <Badge variant="destructive" className="gap-1"><XCircle className="h-3 w-3" />Rejected</Badge>;
    }
    if (order.status === 'fulfilled') {
      return <Badge className="bg-violet-500/10 text-violet-700 dark:text-violet-400 border-violet-500/20 gap-1"><PackageIcon className="h-3 w-3" />Fulfilled</Badge>;
    }
    if (order.status === 'approved') {
      return <Badge className="bg-emerald-500/10 text-emerald-700 dark:text-emerald-400 border-emerald-500/20 gap-1"><CheckCircle className="h-3 w-3" />Approved</Badge>;
    }

    // Pending - show approval stage
    if (!order.approval_stage || order.approval_stage === 'maker') {
      return (
        <div className="flex items-center gap-2">
          <Badge variant="secondary" className="gap-1">
            <UserCog className="h-3 w-3" />Pending Review
          </Badge>
        </div>
      );
    }
    
    if (order.approval_stage === 'checker') {
      return (
        <div className="flex items-center gap-2">
          <Badge className="bg-blue-500/10 text-blue-700 dark:text-blue-400 border-blue-500/20 gap-1">
            <UserCheck className="h-3 w-3" />Checker Approved
          </Badge>
          <ArrowRight className="h-4 w-4 text-muted-foreground" />
          <Badge variant="outline">Awaiting Approver</Badge>
        </div>
      );
    }

    return null;
  };

  const getActionButtons = (order) => {
    const isChecker = ['super_admin', 'tenant_admin', 'asset_manager'].includes(user?.role);
    const isApprover = ['super_admin', 'tenant_admin'].includes(user?.role);

    if (order.status === 'rejected' || order.status === 'fulfilled') {
      return null;
    }

    // Approved order - dispatch a real unit from store
    if (order.status === 'approved' && isChecker) {
      return (
        <Button
          size="sm"
          className="bg-violet-600 hover:bg-violet-700"
          onClick={() => openDispatchDialog(order)}
          data-testid={`dispatch-btn-${order.id}`}
        >
          <Truck className="h-4 w-4 mr-1" />
          Dispatch
        </Button>
      );
    }

    // Pending order - needs checker approval
    if (order.status === 'pending' && (!order.approval_stage || order.approval_stage === 'maker')) {
      if (isChecker) {
        return (
          <div className="flex gap-2">
            <Button disabled={handleCheckerApproveBusy} 
              size="sm" 
              onClick={() => handleCheckerApprove(order.id)}
              data-testid={`checker-approve-btn-${order.id}`}
              className="bg-blue-600 hover:bg-blue-700"
            >
              <UserCheck className="h-4 w-4 mr-1" />
              Checker Approve
            </Button>
            <Button 
              size="sm" 
              variant="destructive"
              onClick={() => openRejectDialog(order)}
              data-testid={`reject-btn-${order.id}`}
            >
              Reject
            </Button>
          </div>
        );
      }
      return <Badge variant="outline">Awaiting Checker</Badge>;
    }

    // Checker approved - needs approver
    if (order.approval_stage === 'checker' && isApprover) {
      return (
        <div className="flex gap-2">
          <Button disabled={handleApproverApproveBusy} 
            size="sm" 
            onClick={() => handleApproverApprove(order.id)}
            data-testid={`approver-approve-btn-${order.id}`}
            className="bg-emerald-600 hover:bg-emerald-700"
          >
            <CheckCircle className="h-4 w-4 mr-1" />
            Final Approve
          </Button>
          <Button 
            size="sm" 
            variant="destructive"
            onClick={() => openRejectDialog(order)}
            data-testid={`reject-btn-${order.id}`}
          >
            Reject
          </Button>
        </div>
      );
    }

    if (order.approval_stage === 'checker' && !isApprover) {
      return <Badge variant="outline">Awaiting Approver</Badge>;
    }

    return null;
  };

  const canManage = ['super_admin', 'tenant_admin', 'asset_manager'].includes(user?.role);

  return (
    <DashboardLayout>
      <div className="p-6 md:p-8 max-w-7xl mx-auto animate-fade-in" data-testid="orders-page">
        <div className="mb-8 flex flex-wrap items-center justify-between gap-4">
          <div>
            <h1 className="text-2xl md:text-3xl font-bold font-heading tracking-tight mb-1">
              Orders
            </h1>
            <p className="text-sm text-muted-foreground">
              Manage asset orders with maker-checker-approver workflow
            </p>
          </div>
          {canManage && (
            <Button variant="outline" onClick={handleExportCSV}>
              <Download className="h-4 w-4 mr-2" />
              Export CSV
            </Button>
          )}
        </div>

        {/* Workflow Explanation */}
        <Card className="mb-6 bg-gradient-to-r from-primary/5 to-violet-500/5 border-primary/20">
          <CardContent className="p-4">
            <div className="flex flex-wrap items-center gap-4">
              <div className="flex items-center gap-2">
                <div className="bg-muted p-2 rounded">
                  <UserCog className="h-5 w-5 text-slate-600" />
                </div>
                <div>
                  <p className="text-sm font-semibold">Maker</p>
                  <p className="text-xs text-muted-foreground">Creates order</p>
                </div>
              </div>
              <ArrowRight className="hidden sm:block h-5 w-5 text-slate-400" />
              <div className="flex items-center gap-2">
                <div className="bg-blue-500/10 p-2 rounded-md">
                  <UserCheck className="h-5 w-5 text-blue-600 dark:text-blue-400" />
                </div>
                <div>
                  <p className="text-sm font-semibold">Checker</p>
                  <p className="text-xs text-muted-foreground">Reviews & verifies</p>
                </div>
              </div>
              <ArrowRight className="hidden sm:block h-5 w-5 text-slate-400" />
              <div className="flex items-center gap-2">
                <div className="bg-emerald-500/10 p-2 rounded-md">
                  <CheckCircle className="h-5 w-5 text-emerald-600 dark:text-emerald-400" />
                </div>
                <div>
                  <p className="text-sm font-semibold">Approver</p>
                  <p className="text-xs text-muted-foreground">Final authorization</p>
                </div>
              </div>
            </div>
          </CardContent>
        </Card>

        <Card>
          <CardHeader>
            <CardTitle>All Orders</CardTitle>
          </CardHeader>
          <CardContent>
            {loading ? (
              <div className="space-y-3">
                {[...Array(5)].map((_, i) => (
                  <div key={i} className="h-16 shimmer rounded-md"></div>
                ))}
              </div>
            ) : orders.length === 0 ? (
              <div className="text-center py-12">
                <PackageIcon className="h-16 w-16 mx-auto text-muted-foreground mb-4" />
                <p className="text-muted-foreground font-medium mb-2">No orders found</p>
                {user?.role === 'employee' && (
                  <p className="text-sm text-muted-foreground mb-4">
                    To place a new order, go to the Product Catalog and click <strong>Order Now</strong> on any product.
                  </p>
                )}
                {user?.role === 'employee' && (
                  <button
                    onClick={() => navigate('/products')}
                    className="inline-flex items-center gap-2 px-4 py-2 bg-primary text-white rounded-lg text-sm font-medium hover:bg-primary/90"
                  >
                    <ShoppingCart className="h-4 w-4" />
                    Go to Product Catalog
                  </button>
                )}
              </div>
            ) : (
              <div className="overflow-x-auto">
                <Table>
                  <TableHeader>
                    <TableRow>
                      <TableHead>Product</TableHead>
                      <TableHead>Quantity</TableHead>
                      {user.role !== 'employee' && <TableHead>Ordered By</TableHead>}
                      <TableHead>Approval Stage</TableHead>
                      <TableHead>Date</TableHead>
                      {canManage && <TableHead>Actions</TableHead>}
                    </TableRow>
                  </TableHeader>
                  <TableBody>
                    {orders.map((order) => (
                      <TableRow key={order.id} data-testid={`order-row-${order.id}`}>
                        <TableCell className="font-medium">
                          {products[order.product_id]?.name || 'Unknown Product'}
                        </TableCell>
                        <TableCell>
                          <span className="font-mono font-semibold">{order.quantity}</span>
                        </TableCell>
                        {user.role !== 'employee' && (
                          <TableCell>{users[order.user_id]?.name || 'Unknown User'}</TableCell>
                        )}
                        <TableCell>
                          {getApprovalStageBadge(order)}
                          {order.status !== 'rejected' && (
                            <div className="mt-2 flex items-center gap-1 flex-wrap text-[11px]" data-testid={`order-trail-${order.id}`}>
                              {orderTrail(order).map((step, i) => (
                                <React.Fragment key={step.label}>
                                  {i > 0 && <span className="text-muted-foreground">›</span>}
                                  <span className={step.done ? 'text-emerald-600 dark:text-emerald-400 font-medium' : 'text-muted-foreground'}>
                                    {step.done ? '✓ ' : ''}{step.label}
                                  </span>
                                </React.Fragment>
                              ))}
                            </div>
                          )}
                          {order.status === 'fulfilled' && !order.received_at && (order.user_id === user.id || canManage) && (
                            <Button disabled={handleConfirmReceivedBusy}
                              size="sm"
                              variant="outline"
                              className="mt-2 h-7 text-xs"
                              onClick={() => handleConfirmReceived(order)}
                              data-testid={`confirm-received-${order.id}`}
                            >
                              <CheckCircle className="h-3 w-3 mr-1" />
                              Confirm received
                            </Button>
                          )}
                          {order.received_at && (
                            <div className="mt-1 text-xs text-muted-foreground">
                              Received on {new Date(order.received_at).toLocaleDateString()}
                            </div>
                          )}
                          {order.status === 'fulfilled' && (order.dispatched_location || order.dispatched_asset_tag) && (
                            <div className="mt-1 text-xs text-muted-foreground flex items-center gap-1" data-testid={`dispatch-info-${order.id}`}>
                              <Truck className="h-3 w-3 shrink-0" />
                              <span>
                                {order.dispatched_asset_tag && <strong>{order.dispatched_asset_tag}</strong>}
                                {order.dispatched_location && <> sent to {order.dispatched_location}</>}
                                {order.dispatched_at && <> on {new Date(order.dispatched_at).toLocaleDateString()}</>}
                              </span>
                            </div>
                          )}
                        </TableCell>
                        <TableCell className="text-sm text-muted-foreground">
                          {new Date(order.created_at).toLocaleDateString()}
                        </TableCell>
                        {canManage && (
                          <TableCell>
                            <div className="flex gap-2 items-center">
                              {getActionButtons(order)}
                              {order.status !== 'fulfilled' && (
                                <Button
                                  size="sm"
                                  variant="ghost"
                                  className="text-destructive hover:text-destructive"
                                  aria-label="Delete order"
                                  onClick={() => { setOrderToDelete(order); setDeleteDialogOpen(true); }}
                                >
                                  <Trash2 className="h-4 w-4" />
                                </Button>
                              )}
                            </div>
                          </TableCell>
                        )}
                      </TableRow>
                    ))}
                  </TableBody>
                </Table>
              </div>
            )}
          </CardContent>
        </Card>
      </div>

      {/* Reject Dialog */}
      <Dialog open={rejectDialogOpen} onOpenChange={setRejectDialogOpen}>
        <DialogContent data-testid="reject-order-dialog">
          <DialogHeader>
            <DialogTitle>Reject Order</DialogTitle>
            <DialogDescription>
              Please provide a reason for rejecting this order
            </DialogDescription>
          </DialogHeader>
          <div className="space-y-4 py-4">
            <div>
              <Label htmlFor="rejection_reason">Rejection Reason</Label>
              <Textarea
                id="rejection_reason"
                value={rejectionReason}
                onChange={(e) => setRejectionReason(e.target.value)}
                placeholder="e.g., Budget constraints, duplicate order, specifications unclear..."
                rows={4}
                data-testid="rejection-reason-input"
              />
            </div>
          </div>
          <DialogFooter>
            <Button variant="outline" onClick={() => setRejectDialogOpen(false)}>Cancel</Button>
            <Button disabled={handleRejectBusy} variant="destructive" onClick={handleReject} data-testid="confirm-reject-btn">
              Confirm Rejection
            </Button>
          </DialogFooter>
        </DialogContent>
      </Dialog>
      {/* Dispatch Dialog */}
      <Dialog open={dispatchDialogOpen} onOpenChange={setDispatchDialogOpen}>
        <DialogContent data-testid="dispatch-order-dialog">
          <DialogHeader>
            <DialogTitle>Dispatch from Store</DialogTitle>
            <DialogDescription>
              Hand over a specific in-store unit of <strong>{products[dispatchOrder?.product_id]?.name}</strong> to{' '}
              <strong>{users[dispatchOrder?.user_id]?.name || 'the requester'}</strong>.
            </DialogDescription>
          </DialogHeader>
          <div className="space-y-4 py-4">
            {loadingUnits ? (
              <div className="h-10 shimmer rounded-md" />
            ) : availableUnits.length === 0 ? (
              <p className="text-sm text-destructive">
                No units of this product are currently available in store.
              </p>
            ) : (
              <div>
                <Label htmlFor="dispatch_unit">Unit to Dispatch</Label>
                <Select value={selectedUnitId} onValueChange={setSelectedUnitId}>
                  <SelectTrigger id="dispatch_unit" data-testid="dispatch-unit-select">
                    <SelectValue placeholder="Auto-select oldest available unit" />
                  </SelectTrigger>
                  <SelectContent>
                    {availableUnits.map((unit) => (
                      <SelectItem key={unit.id} value={unit.id}>
                        {unit.asset_tag} — S/N {unit.serial_number}
                      </SelectItem>
                    ))}
                  </SelectContent>
                </Select>
                <p className="text-xs text-muted-foreground mt-1">
                  Leave unselected to auto-dispatch the oldest available unit.
                </p>
              </div>
            )}
            {!loadingUnits && availableUnits.length > 0 && (
              <div>
                <Label htmlFor="dispatch_location">Dispatch to (location / address) *</Label>
                <Input
                  id="dispatch_location"
                  list="dispatch-location-options"
                  value={dispatchLocation}
                  onChange={(e) => setDispatchLocation(e.target.value)}
                  placeholder="e.g. Head Office, 3rd Floor"
                  maxLength={300}
                  data-testid="dispatch-location-input"
                />
                <datalist id="dispatch-location-options">
                  {locationOptions.map((name) => <option key={name} value={name} />)}
                </datalist>
                <p className="text-xs text-muted-foreground mt-1">
                  Pick a saved location or type an address. The unit's location is updated to this.
                </p>
                {dispatchOrder?.delivery_notes && (
                  <p className="text-xs mt-2 rounded-md bg-muted px-2 py-1.5">
                    Requester's delivery notes: {dispatchOrder.delivery_notes}
                  </p>
                )}
              </div>
            )}
          </div>
          <DialogFooter>
            <Button variant="outline" onClick={() => setDispatchDialogOpen(false)}>Cancel</Button>
            <Button
              onClick={handleDispatch}
              disabled={(dispatching || loadingUnits || availableUnits.length === 0 || !dispatchLocation.trim()) || handleDispatchBusy}
              data-testid="confirm-dispatch-btn"
            >
              {dispatching ? 'Dispatching...' : dispatchLocation.trim() ? `Dispatch to ${dispatchLocation.trim()}` : 'Confirm Dispatch'}
            </Button>
          </DialogFooter>
        </DialogContent>
      </Dialog>
      {/* Delete Order Confirmation */}
      <Dialog open={deleteDialogOpen} onOpenChange={setDeleteDialogOpen}>
        <DialogContent>
          <DialogHeader>
            <DialogTitle>Delete Order</DialogTitle>
            <DialogDescription>
              Are you sure you want to delete this order for <strong>{products[orderToDelete?.product_id]?.name}</strong>? This cannot be undone.
            </DialogDescription>
          </DialogHeader>
          <DialogFooter>
            <Button variant="outline" onClick={() => setDeleteDialogOpen(false)}>Cancel</Button>
            <Button disabled={handleDeleteOrderBusy} variant="destructive" onClick={handleDeleteOrder}>Delete</Button>
          </DialogFooter>
        </DialogContent>
      </Dialog>
    </DashboardLayout>
  );
};

export default Orders;
