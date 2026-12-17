"use client";

import { useState, useEffect } from "react";
import { useRouter } from "next/navigation";
import { PageContainer } from "@/components/shared/PageContainer";
import { GlassCard } from "@/components/shared/GlassCard";
import { Button, Spinner } from "@sm-visitor/ui";
import { Plus, User, QrCode, Trash2, Calendar, Clock, Shield, Info } from "lucide-react";
import { visitorsAPI } from "@/lib/api";
import { useStore } from "@/lib/store";
import SecureImage from "@/components/ui/SecureImage";
import toast from "react-hot-toast";
import { Dialog, DialogContent, DialogHeader, DialogTitle } from "@/components/ui/dialog";
import { QRCodeSVG } from "qrcode.react";

const CATEGORY_ICONS: Record<string, string> = {
  maid: "🧹",
  cook: "👨‍🍳",
  driver: "🚗",
  delivery: "📦",
  milkman: "🥛",
  car_wash: "🧼",
  dog_walker: "🐕",
  cleaner: "✨",
  supervisor: "👤",
  other: "📋",
};

const CATEGORY_LABELS: Record<string, string> = {
  maid: "Maid",
  cook: "Cook",
  driver: "Driver",
  delivery: "Delivery",
  milkman: "Milkman",
  car_wash: "Car Wash",
  dog_walker: "Dog Walker",
  cleaner: "Cleaner",
  supervisor: "Supervisor",
  other: "Other",
};

const APPROVAL_LABELS: Record<string, string> = {
  always: "Auto-approve",
  within_schedule: "Schedule-based",
  manual: "Manual approval",
  notify_only: "Notify only",
};

const DAY_LABELS: Record<number, string> = {
  1: "Mon",
  2: "Tue",
  3: "Wed",
  4: "Thu",
  5: "Fri",
  6: "Sat",
  7: "Sun",
};

type RegularVisitor = {
  _id?: string;
  id?: string;
  name?: string;
  phone?: string | null;
  photo_url?: string | null;
  photo_needs_reupload?: boolean;
  id_card_photo_url?: string | null;
  id_card_photo_needs_reupload?: boolean;
  category?: string;
  category_label?: string;
  created_by?: string;
  assigned_owner_id?: string | null;
  default_purpose?: string | null;
  created_at?: string;
  approval_status?: string;
  auto_approval?: { rule?: string; rule_label?: string };
  schedule?: {
    enabled?: boolean;
    days_of_week?: number[];
    time_windows?: Array<{ start_time: string; end_time: string }>;
  };
  is_all_flats?: boolean;
  valid_flats?: string[] | null;
  qr_token?: string | null;
};

const getCategoryLabel = (visitor: RegularVisitor): string =>
  visitor.category_label || CATEGORY_LABELS[visitor.category || "other"] || "Other";

const getVisitorId = (visitor: RegularVisitor): string => visitor._id || visitor.id || "";

export default function RegularVisitorsPage() {
  const router = useRouter();
  const ownerId = useStore((state) => state.user?.id);
  const [visitors, setVisitors] = useState<RegularVisitor[]>([]);
  const [isLoading, setIsLoading] = useState(true);
  const [selectedCategory, setSelectedCategory] = useState<string>("all");
  const [qrVisitor, setQrVisitor] = useState<RegularVisitor | null>(null);
  const [infoVisitor, setInfoVisitor] = useState<RegularVisitor | null>(null);

  const canManageVisitor = (visitor: RegularVisitor) =>
    Boolean(ownerId && (visitor.created_by === ownerId || visitor.assigned_owner_id === ownerId));

  const fetchVisitors = async () => {
    try {
      setIsLoading(true);
      const data = await visitorsAPI.getRegularVisitors();
      setVisitors(data);
    } catch (error) {
      console.error("Failed to fetch visitors:", error);
      toast.error("Failed to load regular visitors");
    } finally {
      setIsLoading(false);
    }
  };

  useEffect(() => {
    fetchVisitors();
  }, []);

  const handlePhotoReuploaded = (
    visitorId: string,
    photoUrl: string,
    field: "photo" | "id_card" = "photo"
  ) => {
    const applyPhoto = (visitor: RegularVisitor) =>
      getVisitorId(visitor) === visitorId
        ? {
            ...visitor,
            ...(field === "id_card"
              ? { id_card_photo_url: photoUrl, id_card_photo_needs_reupload: false }
              : { photo_url: photoUrl, photo_needs_reupload: false }),
          }
        : visitor;

    setVisitors((prev) => prev.map(applyPhoto));
    setInfoVisitor((prev) => (prev ? applyPhoto(prev) : prev));
    toast.success("Photo updated");
  };

  const handleDelete = async (visitorId: string) => {
    if (!confirm("Are you sure you want to delete this visitor?")) return;

    try {
      await visitorsAPI.deleteRegularVisitor(visitorId);
      toast.success("Visitor deleted successfully");
      fetchVisitors();
    } catch (error) {
      console.error("Failed to delete visitor:", error);
      toast.error("Failed to delete visitor");
    }
  };

  const formatSchedule = (visitor: RegularVisitor) => {
    const schedule = visitor.schedule;
    if (!schedule?.enabled) return "No schedule";

    const days = schedule.days_of_week?.map((d: number) => DAY_LABELS[d]).join(", ") || "All days";
    const timeWindow = schedule.time_windows?.[0];
    if (timeWindow) {
      return `${days}, ${timeWindow.start_time}-${timeWindow.end_time}`;
    }
    return days;
  };

  const filteredVisitors =
    selectedCategory === "all"
      ? visitors
      : visitors.filter((visitor) => visitor.category === selectedCategory);
  const emptyStateMessage =
    selectedCategory === "all"
      ? "No regular visitors yet. Add one to get started!"
      : `No ${CATEGORY_LABELS[selectedCategory]} visitors found.`;
  let visitorContent;

  if (isLoading) {
    visitorContent = (
      <div className="flex h-60 items-center justify-center">
        <Spinner size="lg" />
      </div>
    );
  } else if (filteredVisitors.length === 0) {
    visitorContent = (
      <GlassCard className="py-12 text-center">
        <p className="text-muted-foreground">{emptyStateMessage}</p>
      </GlassCard>
    );
  } else {
    visitorContent = (
      <div className="grid grid-cols-1 gap-4 md:grid-cols-2 lg:grid-cols-3">
        {filteredVisitors.map((visitor, index) => (
          <GlassCard key={`${getVisitorId(visitor) || "visitor"}-${index}`} className="p-6">
            {/* Header with Photo */}
            <div className="mb-4 flex items-start gap-4">
              {visitor.photo_url ? (
                <SecureImage
                  srcRaw={visitor.photo_url}
                  alt={visitor.name || "Visitor"}
                  className="h-16 w-16 rounded-full object-cover ring-2 ring-primary/20"
                  width={64}
                  unavailable={Boolean(visitor.photo_needs_reupload)}
                  reupload={
                    canManageVisitor(visitor) ? { visitorId: getVisitorId(visitor) } : undefined
                  }
                  onReuploaded={(photoUrl) =>
                    handlePhotoReuploaded(getVisitorId(visitor), photoUrl)
                  }
                />
              ) : (
                <div className="flex h-16 w-16 items-center justify-center rounded-full bg-muted ring-2 ring-primary/20">
                  <User className="h-8 w-8 text-muted-foreground" />
                </div>
              )}
              <div className="flex-1">
                <div className="flex items-center gap-2">
                  <h3 className="font-semibold text-foreground">
                    {visitor.name || "Unknown visitor"}
                  </h3>
                  <span className="rounded-full bg-blue-100 px-1.5 py-0.5 text-[10px] font-bold text-blue-700">
                    PERMANENT QR
                  </span>
                </div>
                <p className="text-sm text-muted-foreground">{visitor.phone || "No phone"}</p>
              </div>
            </div>

            <div className="mt-4 flex items-center justify-between border-t border-gray-100 pt-3">
              <div className="flex items-center gap-1.5 text-xs font-medium text-gray-500">
                <div
                  className={`h-2 w-2 rounded-full ${visitor.auto_approval?.rule === "manual" ? "bg-yellow-400" : "bg-green-400"}`}
                />
                {APPROVAL_LABELS[visitor.auto_approval?.rule || "always"]}
              </div>
              <div className="flex items-center gap-1.5 text-xs text-gray-400">
                {visitor.schedule?.enabled ? "📅 Scheduled" : "🔓 24/7 Access"}
              </div>
            </div>

            {/* Category Badge */}
            <div className="mb-3 flex items-center gap-2">
              <span className="text-2xl">{CATEGORY_ICONS[visitor.category || "other"]}</span>
              <span className="text-sm font-medium text-foreground">
                {getCategoryLabel(visitor)}
              </span>
            </div>

            {/* Schedule Info */}
            <div className="mb-3 flex items-start gap-2 text-sm text-muted-foreground">
              <Calendar className="mt-0.5 h-4 w-4 flex-shrink-0" />
              <span>{formatSchedule(visitor)}</span>
            </div>

            {/* Auto-approval Rule */}
            <div className="mb-1.5 flex items-start gap-2 text-sm text-muted-foreground">
              <Clock className="mt-0.5 h-4 w-4 flex-shrink-0" />
              <span>{visitor.auto_approval?.rule_label || "Always auto-approve"}</span>
            </div>

            {/* Targeting Info */}
            <div className="mb-4 flex items-start gap-2 text-sm">
              <Shield className="mt-0.5 h-4 w-4 flex-shrink-0 text-primary" />
              <span className="font-medium text-primary">
                {visitor.is_all_flats
                  ? "Valid for All Flats"
                  : `Valid for: ${visitor.valid_flats?.join(", ") || "Selected Flat"}`}
              </span>
            </div>

            {/* Actions */}
            <div className="flex gap-2">
              <Button
                variant="outline"
                size="sm"
                className="flex-1"
                onClick={() => setQrVisitor(visitor)}
              >
                <QrCode className="mr-2 h-4 w-4" />
                QR Code
              </Button>
              <Button
                variant="outline"
                size="sm"
                className="flex-1"
                onClick={() => setInfoVisitor(visitor)}
              >
                <Info className="mr-2 h-4 w-4" />
                View Info
              </Button>
              {canManageVisitor(visitor) && (
                <Button
                  variant="outline"
                  size="sm"
                  className="text-red-600 hover:bg-red-50 hover:text-red-700"
                  onClick={() => handleDelete(getVisitorId(visitor))}
                >
                  <Trash2 className="h-4 w-4" />
                </Button>
              )}
            </div>
          </GlassCard>
        ))}
      </div>
    );
  }

  return (
    <PageContainer
      title="Regular Visitors"
      description="Manage your regular visitors with QR codes"
      action={
        <Button
          className="ocean-gradient hover:opacity-90"
          onClick={() => router.push("/visitors?action=preapprove")}
        >
          <Plus className="mr-2 h-4 w-4" strokeWidth={1.5} />
          Add Visitor
        </Button>
      }
    >
      {/* Category Filters */}
      <GlassCard className="mb-6">
        <div className="flex flex-wrap gap-2">
          <Button
            variant={selectedCategory === "all" ? "primary" : "outline"}
            size="sm"
            onClick={() => setSelectedCategory("all")}
          >
            All
          </Button>
          {Object.entries(CATEGORY_LABELS).map(([key, label]) => (
            <Button
              key={key}
              variant={selectedCategory === key ? "primary" : "outline"}
              size="sm"
              onClick={() => setSelectedCategory(key)}
            >
              {CATEGORY_ICONS[key]} {label}
            </Button>
          ))}
        </div>
      </GlassCard>

      {visitorContent}

      {/* QR Code Modal */}
      <Dialog open={qrVisitor !== null} onOpenChange={(open) => !open && setQrVisitor(null)}>
        <DialogContent className="max-w-sm">
          <DialogHeader>
            <DialogTitle>QR Code — {qrVisitor?.name}</DialogTitle>
          </DialogHeader>
          {qrVisitor?.qr_token ? (
            <div className="flex flex-col items-center gap-4 py-2">
              <div className="rounded-xl border border-border/50 bg-card p-4 shadow-inner">
                <QRCodeSVG
                  value={qrVisitor.qr_token}
                  size={220}
                  level="H"
                  marginSize={0}
                  bgColor="transparent"
                  fgColor="currentColor"
                  className="text-foreground"
                />
              </div>
              <p className="text-center text-sm text-muted-foreground">
                Share this QR code with <span className="font-semibold">{qrVisitor.name}</span> for
                permanent gate access.
              </p>
            </div>
          ) : (
            <p className="py-4 text-center text-muted-foreground">QR code not available.</p>
          )}
        </DialogContent>
      </Dialog>

      {/* View Information Modal */}
      <Dialog open={infoVisitor !== null} onOpenChange={(open) => !open && setInfoVisitor(null)}>
        <DialogContent className="max-w-md">
          <DialogHeader>
            <DialogTitle>Visitor Details</DialogTitle>
          </DialogHeader>
          {infoVisitor && (
            <div className="space-y-4">
              {/* Photo + Name */}
              <div className="flex items-center gap-4">
                {infoVisitor.photo_url ? (
                  <SecureImage
                    srcRaw={infoVisitor.photo_url}
                    alt={infoVisitor.name || "Visitor"}
                    className="h-20 w-20 rounded-full object-cover ring-2 ring-primary/20"
                    width={80}
                    unavailable={Boolean(infoVisitor.photo_needs_reupload)}
                    reupload={
                      canManageVisitor(infoVisitor)
                        ? { visitorId: getVisitorId(infoVisitor) }
                        : undefined
                    }
                    onReuploaded={(photoUrl) =>
                      handlePhotoReuploaded(getVisitorId(infoVisitor), photoUrl)
                    }
                  />
                ) : (
                  <div className="flex h-20 w-20 items-center justify-center rounded-full bg-muted ring-2 ring-primary/20">
                    <User className="h-10 w-10 text-muted-foreground" />
                  </div>
                )}
                <div>
                  <h3 className="text-lg font-semibold">{infoVisitor.name || "Unknown visitor"}</h3>
                  <p className="text-sm text-muted-foreground">{infoVisitor.phone || "No phone"}</p>
                  <span className="mt-1 inline-block rounded-full bg-blue-100 px-2 py-0.5 text-[10px] font-bold text-blue-700">
                    PERMANENT QR
                  </span>
                </div>
              </div>

              {(infoVisitor.id_card_photo_url || infoVisitor.id_card_photo_needs_reupload) && (
                <div className="space-y-2">
                  <p className="text-sm font-medium text-foreground">ID Card Photo</p>
                  <SecureImage
                    srcRaw={infoVisitor.id_card_photo_url}
                    alt={`${infoVisitor.name || "Visitor"} ID card`}
                    className="h-40 w-full rounded-lg object-contain ring-1 ring-border"
                    width={640}
                    height={360}
                    unavailable={Boolean(infoVisitor.id_card_photo_needs_reupload)}
                    reupload={
                      canManageVisitor(infoVisitor)
                        ? { visitorId: getVisitorId(infoVisitor), field: "id_card" }
                        : undefined
                    }
                    onReuploaded={(photoUrl) =>
                      handlePhotoReuploaded(getVisitorId(infoVisitor), photoUrl, "id_card")
                    }
                  />
                </div>
              )}

              <div className="divide-y divide-border rounded-lg border">
                <div className="flex justify-between px-4 py-2.5 text-sm">
                  <span className="text-muted-foreground">Category</span>
                  <span className="font-medium">
                    {CATEGORY_ICONS[infoVisitor.category || "other"]}{" "}
                    {getCategoryLabel(infoVisitor)}
                  </span>
                </div>
                <div className="flex justify-between px-4 py-2.5 text-sm">
                  <span className="text-muted-foreground">Default Purpose</span>
                  <span className="font-medium">{infoVisitor.default_purpose || "—"}</span>
                </div>
                <div className="flex justify-between px-4 py-2.5 text-sm">
                  <span className="text-muted-foreground">Schedule</span>
                  <span className="font-medium">{formatSchedule(infoVisitor)}</span>
                </div>
                <div className="flex justify-between px-4 py-2.5 text-sm">
                  <span className="text-muted-foreground">Approval Rule</span>
                  <span className="font-medium">
                    {infoVisitor.auto_approval?.rule_label || "Always auto-approve"}
                  </span>
                </div>
                <div className="flex justify-between px-4 py-2.5 text-sm">
                  <span className="text-muted-foreground">Valid For</span>
                  <span className="font-medium">
                    {infoVisitor.is_all_flats
                      ? "All Flats"
                      : infoVisitor.valid_flats?.join(", ") || "Selected Flat"}
                  </span>
                </div>
                <div className="flex justify-between px-4 py-2.5 text-sm">
                  <span className="text-muted-foreground">Added On</span>
                  <span className="font-medium">
                    {infoVisitor.created_at
                      ? new Date(infoVisitor.created_at).toLocaleDateString([], {
                          day: "numeric",
                          month: "short",
                          year: "numeric",
                        })
                      : "—"}
                  </span>
                </div>
              </div>
            </div>
          )}
        </DialogContent>
      </Dialog>
    </PageContainer>
  );
}
