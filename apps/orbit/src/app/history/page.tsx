/**
 * History Page
 * Displays today's visits with search and filter capabilities
 */
"use client";

import { useState, useEffect } from "react";
import { useRouter } from "next/navigation";
import { Button, Input, Modal, Spinner, StatusBadge } from "@sm-visitor/ui";
import { GlassCard } from "@/components/GlassCard";
import { visitsAPI } from "@/lib/api";
import { formatTime } from "@/lib/utils";
import { useStore, type Visit } from "@/lib/store";
import toast from "react-hot-toast";
import { ArrowLeft, Search } from "lucide-react";
import SecureImage from "@/components/ui/SecureImage";
import { RecordDetailsModal } from "@/components/RecordDetailsModal";
import { fetchOrbitRecordDetails, type OrbitRecordDetails } from "@/lib/record-details";

export default function HistoryPage() {
  const router = useRouter();
  const { todayVisits, setTodayVisits } = useStore();
  const [searchQuery, setSearchQuery] = useState("");
  const [statusFilter, setStatusFilter] = useState("all");
  const [isLoading, setIsLoading] = useState(true);
  const [selectedVisit, setSelectedVisit] = useState<OrbitRecordDetails | null>(null);
  const [isLoadingDetails, setIsLoadingDetails] = useState(false);
  const [checkingOutVisitId, setCheckingOutVisitId] = useState<string | null>(null);
  const [supervisorExit, setSupervisorExit] = useState<Visit | null>(null);
  const [exitReason, setExitReason] = useState("");

  const isActiveVisit = (visit: Visit) =>
    visit.source_record_type !== "regular_visitor" &&
    visit.is_current_active === true &&
    !visit.exit_time;

  useEffect(() => {
    const params = new URLSearchParams(window.location.search);
    const statusParam = params.get("status");
    if (statusParam) setStatusFilter(statusParam);
  }, []);

  useEffect(() => {
    fetchVisits();
  }, []);

  const fetchVisits = async () => {
    try {
      const response = await visitsAPI.getTodayVisits();
      setTodayVisits(response);
    } catch (error: any) {
      console.error("Failed to fetch visits:", error);
      toast.error("Failed to load visits");
    } finally {
      setIsLoading(false);
    }
  };

  const search = searchQuery.toLowerCase();
  const filteredVisits = todayVisits.filter((visit) => {
    if (!(visit.name || visit.name_snapshot || "").toLowerCase().includes(search)) return false;
    if (statusFilter === "active") return isActiveVisit(visit);
    return statusFilter === "all" || visit.status === statusFilter;
  });

  const handleViewDetails = async (visit: Visit) => {
    setIsLoadingDetails(true);
    try {
      const details = await fetchOrbitRecordDetails({
        id: visit.id,
        source_record_type: visit.source_record_type,
      });
      setSelectedVisit(details);
    } catch (error: any) {
      console.error("Failed to fetch visit details:", error);
      toast.error("Failed to load visit details");
    } finally {
      setIsLoadingDetails(false);
    }
  };

  const handleCheckout = async (visitId: string, reason?: string) => {
    setCheckingOutVisitId(visitId);
    try {
      const { exit_time, exit_reason, is_current_active } = await visitsAPI.checkout(
        visitId,
        reason
      );
      setTodayVisits(
        useStore
          .getState()
          .todayVisits.map((visit) =>
            visit.id === visitId ? { ...visit, exit_time, exit_reason, is_current_active } : visit
          )
      );
      setSupervisorExit(null);
      toast.success("Exit time recorded");
    } catch (error: any) {
      if (error.response?.status === 409) {
        setSupervisorExit(null);
        await fetchVisits();
      }
      toast.error(error.response?.data?.detail || "Failed to record exit time");
    } finally {
      setCheckingOutVisitId(null);
    }
  };

  const handleExit = (visit: Visit) => {
    if (visit.category === "supervisor") {
      setExitReason("");
      setSupervisorExit(visit);
      return;
    }
    void handleCheckout(visit.id);
  };

  const handleCancel = async (visitId: string) => {
    if (!confirm("Are you sure you want to cancel this request?")) return;
    try {
      await visitsAPI.cancelVisit(visitId);
      toast.success("Request cancelled successfully");
      fetchVisits();
    } catch (error: any) {
      toast.error(error.response?.data?.detail || "Failed to cancel request");
    }
  };

  if (isLoading) {
    return (
      <div className="flex min-h-screen items-center justify-center">
        <Spinner size="lg" />
      </div>
    );
  }

  return (
    <div className="min-h-screen bg-background">
      {/* Header */}
      <header className="sticky top-0 z-10 border-b border-border bg-card shadow-sm">
        <div className="mx-auto max-w-7xl px-4 sm:px-6 lg:px-8">
          <div className="flex h-16 items-center justify-between">
            <div className="flex items-center">
              <Button variant="ghost" size="sm" onClick={() => router.push("/dashboard")}>
                <ArrowLeft className="mr-2 h-4 w-4" />
                Back
              </Button>
              <h1 className="ml-4 text-xl font-bold text-foreground">Today's Log</h1>
            </div>
          </div>
        </div>
      </header>

      {/* Main Content */}
      <main className="mx-auto max-w-7xl px-4 py-8 sm:px-6 lg:px-8">
        {/* Search and Filters */}
        <div className="mb-6 flex flex-col gap-4 sm:flex-row">
          <div className="relative flex-1">
            <Search className="absolute left-3 top-1/2 h-5 w-5 -translate-y-1/2 text-gray-400" />
            <input
              type="text"
              placeholder="Search by visitor name..."
              value={searchQuery}
              onChange={(e) => setSearchQuery(e.target.value)}
              className="w-full rounded-lg border border-border py-2.5 pl-10 pr-4 focus:border-transparent focus:outline-none focus:ring-2 focus:ring-primary"
            />
          </div>
          <select
            value={statusFilter}
            onChange={(e) => setStatusFilter(e.target.value)}
            className="rounded-lg border border-border px-4 py-2.5 focus:border-transparent focus:outline-none focus:ring-2 focus:ring-primary"
          >
            <option value="all">All Status</option>
            <option value="pending">Pending</option>
            <option value="approved">Approved</option>
            <option value="auto_approved">Auto Approved</option>
            <option value="active">Active Now</option>
            <option value="rejected">Rejected</option>
          </select>
        </div>

        {/* Stats */}
        <div className="mb-6 grid grid-cols-1 gap-4 sm:grid-cols-4">
          <GlassCard className="p-4">
            <p className="text-sm text-gray-600">Total Visits</p>
            <p className="text-2xl font-bold text-gray-900">{todayVisits.length}</p>
          </GlassCard>
          <GlassCard className="p-4">
            <p className="text-sm text-gray-600">Pending</p>
            <p className="text-2xl font-bold text-yellow-600">
              {todayVisits.filter((v) => v.status === "pending").length}
            </p>
          </GlassCard>
          <GlassCard className="p-4">
            <p className="text-sm text-gray-600">Approved</p>
            <p className="text-2xl font-bold text-green-600">
              {
                todayVisits.filter((v) => v.status === "approved" || v.status === "auto_approved")
                  .length
              }
            </p>
          </GlassCard>
          <GlassCard className="p-4">
            <p className="text-sm text-gray-600">Active Now</p>
            <p className="text-2xl font-bold text-primary">
              {todayVisits.filter(isActiveVisit).length}
            </p>
          </GlassCard>
        </div>

        {/* Visits List */}
        {filteredVisits.length === 0 ? (
          <GlassCard className="p-8 text-center">
            <p className="text-gray-600">
              {searchQuery || statusFilter !== "all"
                ? "No visits match your filters"
                : "No visits recorded today"}
            </p>
          </GlassCard>
        ) : (
          <div className="space-y-4">
            {filteredVisits.map((visit) => (
              <GlassCard key={visit.id} className="p-4 hover:shadow-lg">
                <div className="flex items-center gap-4">
                  <SecureImage
                    width={64}
                    srcRaw={visit.photo_snapshot_url}
                    alt={visit.name_snapshot}
                    className="h-16 w-16 rounded-full border-2 border-gray-200 object-cover"
                  />
                  <div className="min-w-0 flex-1">
                    <div className="flex items-start justify-between">
                      <div>
                        <div className="flex items-center gap-2">
                          <h3 className="font-semibold text-gray-900">{visit.name_snapshot}</h3>
                          {visit.is_all_flats && (
                            <span className="bg-blue-100 text-blue-700 text-[10px] px-1.5 py-0.5 rounded font-bold uppercase">
                              Broadcast
                            </span>
                          )}
                        </div>
                        {visit.phone_snapshot && (
                          <p className="text-sm text-gray-600">{visit.phone_snapshot}</p>
                        )}
                        <p className="text-sm font-medium text-primary">
                          To:{" "}
                          {visit.is_all_flats
                            ? "Society (Random 3)"
                            : visit.target_flat_ids?.join(", ") || visit.owner_id}
                        </p>
                        <p className="text-sm text-gray-600">{visit.purpose}</p>
                        {visit.category === "supervisor" && (
                          <p className="text-sm font-medium text-gray-600">Supervisor</p>
                        )}
                      </div>
                      <StatusBadge status={visit.status} />
                    </div>
                    <div className="mt-2 flex flex-wrap items-center gap-x-4 gap-y-1 text-sm text-gray-500">
                      <span>Entry: {visit.entry_time ? formatTime(visit.entry_time) : "N/A"}</span>
                      <span>Exit: {visit.exit_time ? formatTime(visit.exit_time) : "—"}</span>
                    </div>
                    {visit.exit_reason && (
                      <p className="mt-1 text-sm text-gray-500 break-words">
                        Exit reason: {visit.exit_reason}
                      </p>
                    )}
                  </div>
                  <div className="flex flex-col gap-2">
                    <Button
                      onClick={() => handleViewDetails(visit)}
                      size="sm"
                      variant="secondary"
                      disabled={isLoadingDetails}
                    >
                      {isLoadingDetails ? "..." : "Details"}
                    </Button>
                    {isActiveVisit(visit) && (
                      <Button
                        onClick={() => handleExit(visit)}
                        size="sm"
                        disabled={checkingOutVisitId !== null}
                        isLoading={checkingOutVisitId === visit.id}
                      >
                        Exit
                      </Button>
                    )}
                    {visit.status === "pending" && (
                      <Button onClick={() => handleCancel(visit.id)} size="sm" variant="danger">
                        Cancel
                      </Button>
                    )}
                  </div>
                </div>
              </GlassCard>
            ))}
          </div>
        )}
      </main>

      {/* Visit Details Modal */}
      <RecordDetailsModal
        record={selectedVisit}
        open={selectedVisit !== null}
        onClose={() => setSelectedVisit(null)}
      />

      {supervisorExit && (
        <Modal
          isOpen
          onClose={() => checkingOutVisitId === null && setSupervisorExit(null)}
          title="Record supervisor exit"
          size="sm"
        >
          <form
            className="space-y-4"
            onSubmit={(event) => {
              event.preventDefault();
              if (exitReason.trim() && checkingOutVisitId === null) {
                void handleCheckout(supervisorExit.id, exitReason.trim());
              }
            }}
          >
            <p className="text-sm font-medium text-foreground">{supervisorExit.name_snapshot}</p>
            <Input
              label="Exit reason"
              aria-label="Exit reason"
              value={exitReason}
              onChange={(event) => setExitReason(event.target.value)}
              maxLength={500}
              required
              disabled={checkingOutVisitId !== null}
              autoFocus
            />
            <div className="flex justify-end gap-3">
              <Button
                type="button"
                variant="secondary"
                onClick={() => setSupervisorExit(null)}
                disabled={checkingOutVisitId !== null}
              >
                Cancel
              </Button>
              <Button
                type="submit"
                disabled={!exitReason.trim()}
                isLoading={checkingOutVisitId !== null}
              >
                Record exit
              </Button>
            </div>
          </form>
        </Modal>
      )}
    </div>
  );
}

function DetailRow({
  icon,
  label,
  value,
}: {
  icon: React.ReactNode;
  label: string;
  value: string;
}) {
  return (
    <div className="flex items-center gap-3">
      <span className="text-gray-400">{icon}</span>
      <span className="w-20 text-sm text-gray-500">{label}</span>
      <span className="flex-1 text-sm font-medium text-gray-900">{value}</span>
    </div>
  );
}
