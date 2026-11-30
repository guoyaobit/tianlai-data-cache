#ifndef STORE_RECEIVE_RING_BUFFER_H_
#define STORE_RECEIVE_RING_BUFFER_H_
#include "protocol.h"
#include <chrono>
#include <atomic>
#include <memory>
#include <mutex>
#include <string>
#include <vector>

struct RcvFrameHeader {
    // Historical name: one bit per packet slot. Remote slot=(boardId-36)*2+FFT-half.
    uint64_t absolutePeriod = INVALID_PERIOD;
    uint64_t boardMask = 0;
    unsigned ifTrace = 0;
};
struct PoolStatus {
    uint64_t oldest = 0;
    uint64_t settledEnd = 0; // Exclusive upper bound of finalized periods.
    uint64_t latest = 0;
    uint64_t received = 0;
    uint64_t duplicate = 0;
    uint64_t late = 0;
    uint64_t conflicting = 0;
    uint64_t lost = 0;
    uint64_t lossPeriods = 0;
    uint64_t lastLossPeriod = 0;
    uint64_t transitionCapacity = 0;
    uint64_t transitionUsed = 0;
    uint64_t transitionPeak = 0;
    uint64_t lastFreezeMilliseconds = 0;
    uint64_t freezeCount = 0;
    uint64_t lastPacketAgeMilliseconds = 0;
    bool transitionWarning = false;
    bool hasData = false;
    bool ready = false;
};
// One instance per receive port; its mutex protects the active receive state.
// A packet slot identifies one packet position in a period. A remote physical
// board owns two adjacent slots, one for each FFT half.
//
// Normal: A and B hold two consecutive halfPeriods of rolling data.
// beginFreeze: protect event slots in place; live input uses the other bank slot.
// finishFreeze: publish the protected event without copying its payload.
// release: after durable storage or cancellation, resume A/B rolling reception.
// Event intervals are [start, start + count); settledEnd is also exclusive.
class ReceiveRingBuffer {
  public:
    ReceiveRingBuffer(unsigned portIndex, size_t halfPeriods, size_t transitionPeriods,
                      size_t maxEventPeriods, unsigned packetSlots, unsigned packetsPerBoard,
                      unsigned packetBytes,
                      unsigned reorderPeriods, unsigned settleMilliseconds,
                      unsigned transitionWarnPercent, bool prefault,
                      unsigned serverId, const std::string &sharedMemoryDirectory);
    ~ReceiveRingBuffer();
    bool receive(uint64_t period, unsigned packetSlot, unsigned ifTrace,
                 const unsigned char *packet);
    PoolStatus status() const;
    void beginFreeze(uint64_t start, uint64_t count);
    void finishFreeze();
    void release();
    uint64_t missingPackets() const;
    void noteIgnoredPacket() { ignoredPackets.fetch_add(1, std::memory_order_relaxed); }
    uint64_t ignoredPacketCount() const { return ignoredPackets.load(std::memory_order_relaxed); }
    void appendEventFrame(uint64_t period, std::vector<unsigned char> &out) const;
    bool isFrozen() const;
    unsigned packetSlotCount() const { return packetSlots; }
    unsigned packetsPerPhysicalBoard() const { return packetsPerBoard; }
    unsigned physicalBoardCount() const { return physicalBoards; }

  private:
    struct Allocation;
    struct BoardBuffer;
    struct Buffer;
    enum Mode {
        NORMAL,     // Both banks participate in the rolling history.
        SINGLE      // Event slots stay protected; other slots receive live packets.
    };
    uint64_t settledEndUnlocked() const;
    uint64_t settledEndUnlocked(std::chrono::steady_clock::time_point now) const;
    PoolStatus statusUnlocked() const;
    const Buffer *find(uint64_t p) const;
    void detectPacketLoss(std::chrono::steady_clock::time_point now,
                          uint64_t previousLatest);
    void addPacketLoss(uint64_t firstPeriod, uint64_t lastPeriod,
                       uint64_t missingPackets, uint64_t affectedPeriods);
    struct LossWarning {
        uint64_t missing = 0, periods = 0, first = 0, last = 0;
    };
    LossWarning takePacketLossWarning(std::chrono::steady_clock::time_point now);
    const Buffer *eventBuffer(uint64_t period) const;
    const unsigned portIndex;
    const size_t half, transitionCapacity, eventLimit;
    const unsigned packetSlots, packetsPerBoard, physicalBoards, packetBytes;
    const unsigned reorder, settleMs, transitionWarnPercent;
    const size_t frameBytes;
    // One payload allocation is partitioned into A/B/transition slabs. Each
    // BoardBuffer is a non-owning strided view into one slab.
    std::unique_ptr<Allocation> allocation;
    std::unique_ptr<Buffer> bank[2], transition;
    mutable std::mutex mutex;
    Mode mode = NORMAL;
    bool haveData = false, frozen = false, consolidated = false;
    unsigned firstBank = 0; // First bank used after anchor in NORMAL mode.
    uint64_t anchor = 0;
    uint64_t oldest = 0;
    uint64_t latest = 0;
    // Slot pointers for the latest period. The receive mutex protects both.
    RcvFrameHeader *latestHeader = nullptr;
    unsigned char *latestFrame = nullptr;
    uint64_t finalizedEnd = 0;
    uint64_t eventStart = 0;
    uint64_t eventCount = 0;
    // 0/1 selects the immutable bank for each event period; 2 means missing.
    std::vector<unsigned char> eventBanks;
    uint64_t received = 0;
    uint64_t duplicate = 0;
    uint64_t late = 0;
    uint64_t conflicting = 0;
    uint64_t transitionPeak = 0;
    uint64_t lastFreezeMilliseconds = 0;
    uint64_t freezeCount = 0;
    uint64_t nextLossCheck = 0;
    uint64_t pendingMissingPackets = 0;
    uint64_t pendingMissingPeriods = 0;
    uint64_t pendingFirstMissingPeriod = 0;
    uint64_t pendingLastMissingPeriod = 0;
    uint64_t lostPackets = 0;
    std::atomic<uint64_t> ignoredPackets{0};
    uint64_t lossPeriods = 0;
    uint64_t lastLossPeriod = 0;
    bool transitionWarningLogged = false;
    std::chrono::steady_clock::time_point freezeStarted;
    std::chrono::steady_clock::time_point lastReceive;
    std::chrono::steady_clock::time_point lastLossWarning;
};
#endif
