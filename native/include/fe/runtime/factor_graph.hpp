#pragma once
/**
 * FactorGraph — a compiled, push-based DAG for a single factor.
 *
 * Usage:
 *   FactorGraph g;
 *   int close = g.add_input("close");
 *   int ma    = g.add_rolling(Op::MA, close, 120);
 *   int dev   = g.add_binary(Op::SUB, close, ma);
 *   int vol   = g.add_rolling(Op::TS_STD, close, 60);
 *   int sig   = g.add_binary(Op::DIV, dev, vol);
 *   g.compile();
 *
 *   // per tick:
 *   g.push_bar(close_val, volume_val, open_val, high_val, low_val, ret_val,
 *              vwap_val, buy_vol_val, sell_vol_val);
 *   if (g.ready()) { float signal = g.output(); }
 */

#include <cassert>
#include <cmath>
#include <memory>
#include <string>
#include <variant>
#include <vector>

#include "fe/runtime/kernels.hpp"

namespace fe::runtime {

// ── Op enum ─────────────────────────────────────────────────────

enum class Op {
    // Inputs
    INPUT_CLOSE, INPUT_VOLUME, INPUT_OPEN, INPUT_HIGH, INPUT_LOW, INPUT_RET,
    INPUT_VWAP, INPUT_BUY_VOL, INPUT_SELL_VOL,
    INPUT_SPOT_OPEN, INPUT_SPOT_HIGH, INPUT_SPOT_LOW, INPUT_SPOT_CLOSE,
    INPUT_SPOT_VOLUME, INPUT_SPOT_QUOTE_VOLUME, INPUT_SPOT_TRADE_COUNT,
    INPUT_SPOT_TAKER_BUY_VOLUME, INPUT_SPOT_TAKER_BUY_QUOTE_VOLUME,
    INPUT_SPOT_RET, INPUT_SPOT_PX_SCALE,
    INPUT_FUNDING_RATE, INPUT_FUNDING_INTERVAL_HOURS, INPUT_FUNDING_RATE_8H,

    // P0 unary (stateless)
    NEG, ABS, LOG, SQR, INV, SIGN, TANH, SLOG1P, SQRT, SIGN_SQRT,

    // P0 binary (stateless)
    ADD, SUB, MUL, DIV, FMAX, FMIN,

    // P0 scalar ops: op(node, scalar) or op(scalar, node)
    ADD_SCALAR, SUB_SCALAR, MUL_SCALAR, DIV_SCALAR,
    SCALAR_SUB, SCALAR_DIV,

    // P1 rolling (single-input, stateful)
    MA, TS_SUM, TS_STD, TS_VARI, EMA,
    TS_MIN, TS_MAX, TS_RANK, TS_ZSCORE,
    DELAY, TS_DIFF, TS_PCT,

    // P2 bivariate / special
    CORR, TS_COV, TS_BETA, TS_INTERCEPT, TS_COS, AUTOCORR, TS_MINMAX_DIFF, TS_SKEW, TS_KURT,

    // P2b rolling normalized
    TS_CV, TS_NORM,

    // P3 complex
    TS_MED, TS_MAD, TS_WMA, TS_MAX_DIFF, TS_MIN_DIFF,

    // P2c momentum / technical
    TS_RSI, TS_CCI,

    // P2d conditional rolling
    TS_SUM_POS, TS_POS_RATIO, TS_UP_DOWN_RATIO,

    // Optimized variants
    TREAP_TS_RANK,  // O(log t) TsRank via Treap order-statistic tree

    // Derived / aliases
    PCT_CHANGE,  // (x - delay(x,1)) / (delay(x,1) + eps)
    TS_GROWTH,   // alias for TS_PCT: (x - x[t-n]) / x[t-n]
};

// ── Kernel variant ──────────────────────────────────────────────
// All stateful push-level kernels packed into a variant.
// P0 stateless ops use std::monostate — their logic is inline in push_bar()
// via direct calls to fe::ops:: scalar functions.

using KernelVar = std::variant<
    std::monostate,                         // P0 stateless ops
    fe::ops::RollingMeanKernel,             // directly from ops/
    fe::ops::RollingSumKernel,              // directly from ops/
    fe::ops::RollingStdKernel,              // directly from ops/
    RollingVarComposite,                    // composite: Std → square
    fe::ops::EmaKernel,                     // directly from ops/
    fe::ops::RollingMinKernel,              // directly from ops/
    fe::ops::RollingMaxKernel,              // directly from ops/
    TsRankPush,                             // new: brute-force O(t)
    TsZscoreComposite,                      // composite: Mean + Std
    fe::ops::DelayKernel,                   // directly from ops/
    TsDiffComposite,                        // composite: Delay
    TsPctComposite,                         // composite: Delay
    CorrPush,                               // new: push-level Pearson
    CovPush,                                // push-level sample covariance
    BetaPush,                               // push-level OLS slope
    InterceptPush,                          // push-level OLS intercept
    CosPush,                                // push-level cosine similarity
    AutocorrPush,                           // composite: Delay + Corr
    TsMinMaxDiffPush,                       // new: dual monotonic deque
    TsCvComposite,                          // composite: std/|mean|
    TsNormComposite,                        // composite: (x-min)/(max-min)
    RsiPush,                                // Wilder's RSI
    CciPush,                                // Lambert's CCI
    SumPosPush,                             // rolling sum of positives
    PosRatioPush,                           // rolling positive ratio
    UpDownRatioPush,                        // rolling up/down ratio
    TsSkewPush,                             // new: brute-force O(t)
    TsKurtPush,                             // new: brute-force O(t)
    TsMedPush,                              // new: sorted buffer
    TsMadPush,                              // new: two-pass median
    TsWmaPush,                              // new: weighted average
    TsMaxDiffPush,                          // new: monotonic deque
    TsMinDiffPush,                          // new: monotonic deque
    TreapTsRankPush                         // O(log t) TsRank via Treap
>;

// ── FactorNode ──────────────────────────────────────────────────

struct FactorNode {
    Op op;
    int input_a = -1;     // index into values_[]
    int input_b = -1;     // for binary / bivariate ops
    int window  = 0;
    float scalar = 0.0f;  // for scalar ops
    KernelVar kernel;     // holds the stateful kernel (or monostate)
};

// ── FactorGraph ─────────────────────────────────────────────────

class FactorGraph {
public:
    FactorGraph() = default;

    // ── Build API (call before compile) ──────────────────────────

    int add_input(const std::string& feature) {
        FactorNode node;
        if      (feature == "close")    node.op = Op::INPUT_CLOSE;
        else if (feature == "volume")  node.op = Op::INPUT_VOLUME;
        else if (feature == "open")    node.op = Op::INPUT_OPEN;
        else if (feature == "high")    node.op = Op::INPUT_HIGH;
        else if (feature == "low")     node.op = Op::INPUT_LOW;
        else if (feature == "ret")     node.op = Op::INPUT_RET;
        else if (feature == "vwap")    node.op = Op::INPUT_VWAP;
        else if (feature == "buy_vol") node.op = Op::INPUT_BUY_VOL;
        else if (feature == "sell_vol")node.op = Op::INPUT_SELL_VOL;
        else if (feature == "spot_open") node.op = Op::INPUT_SPOT_OPEN;
        else if (feature == "spot_high") node.op = Op::INPUT_SPOT_HIGH;
        else if (feature == "spot_low") node.op = Op::INPUT_SPOT_LOW;
        else if (feature == "spot_close") node.op = Op::INPUT_SPOT_CLOSE;
        else if (feature == "spot_volume") node.op = Op::INPUT_SPOT_VOLUME;
        else if (feature == "spot_quote_volume") node.op = Op::INPUT_SPOT_QUOTE_VOLUME;
        else if (feature == "spot_trade_count") node.op = Op::INPUT_SPOT_TRADE_COUNT;
        else if (feature == "spot_taker_buy_volume") node.op = Op::INPUT_SPOT_TAKER_BUY_VOLUME;
        else if (feature == "spot_taker_buy_quote_volume") node.op = Op::INPUT_SPOT_TAKER_BUY_QUOTE_VOLUME;
        else if (feature == "spot_ret") node.op = Op::INPUT_SPOT_RET;
        else if (feature == "spot_px_scale") node.op = Op::INPUT_SPOT_PX_SCALE;
        else if (feature == "funding_rate") node.op = Op::INPUT_FUNDING_RATE;
        else if (feature == "funding_interval_hours") node.op = Op::INPUT_FUNDING_INTERVAL_HOURS;
        else if (feature == "funding_rate_8h") node.op = Op::INPUT_FUNDING_RATE_8H;
        else throw std::invalid_argument(
            "Unknown input feature: \"" + feature + "\". "
            "Supported: close, volume, open, high, low, ret, vwap, buy_vol, sell_vol, "
            "spot_open, spot_high, spot_low, spot_close, spot_volume, spot_quote_volume, "
            "spot_trade_count, spot_taker_buy_volume, spot_taker_buy_quote_volume, "
            "spot_ret, spot_px_scale, funding_rate, funding_interval_hours, funding_rate_8h");
        nodes_.push_back(std::move(node));
        return static_cast<int>(nodes_.size()) - 1;
    }

    int add_unary(Op op, int src) {
        FactorNode node;
        node.op = op;
        node.input_a = src;
        nodes_.push_back(std::move(node));
        return static_cast<int>(nodes_.size()) - 1;
    }

    int add_binary(Op op, int src_a, int src_b) {
        FactorNode node;
        node.op = op;
        node.input_a = src_a;
        node.input_b = src_b;
        nodes_.push_back(std::move(node));
        return static_cast<int>(nodes_.size()) - 1;
    }

    int add_rolling(Op op, int src, int window) {
        if (op == Op::TS_KURT && window < 4)
            throw std::invalid_argument("TS_KURT requires window >= 4, got " + std::to_string(window));
        if (op == Op::TS_SKEW && window < 3)
            throw std::invalid_argument("TS_SKEW requires window >= 3, got " + std::to_string(window));
        if ((op == Op::TS_CV || op == Op::TS_NORM || op == Op::TS_RSI || op == Op::TS_CCI) && window < 2)
            throw std::invalid_argument(
                std::string(op_name(op)) + " requires window >= 2, got " + std::to_string(window));
        if ((op == Op::TS_SUM_POS || op == Op::TS_POS_RATIO || op == Op::TS_UP_DOWN_RATIO) && window < 1)
            throw std::invalid_argument(
                std::string(op_name(op)) + " requires window >= 1, got " + std::to_string(window));
        FactorNode node;
        node.op = op;
        node.input_a = src;
        node.window = window;
        nodes_.push_back(std::move(node));
        return static_cast<int>(nodes_.size()) - 1;
    }

    int add_bivariate(Op op, int src_a, int src_b, int window) {
        if ((op == Op::TS_COV || op == Op::CORR || op == Op::TS_BETA || op == Op::TS_INTERCEPT || op == Op::TS_COS) && window < 2)
            throw std::invalid_argument(
                std::string(op_name(op)) +
                " requires window >= 2, got " + std::to_string(window));
        FactorNode node;
        node.op = op;
        node.input_a = src_a;
        node.input_b = src_b;
        node.window = window;
        nodes_.push_back(std::move(node));
        return static_cast<int>(nodes_.size()) - 1;
    }

    int add_scalar_op(Op op, int src, float scalar) {
        FactorNode node;
        node.op = op;
        node.input_a = src;
        node.scalar = scalar;
        nodes_.push_back(std::move(node));
        return static_cast<int>(nodes_.size()) - 1;
    }

    int add_autocorr(int src, int window, int lag) {
        FactorNode node;
        node.op = Op::AUTOCORR;
        node.input_a = src;
        node.window = window;
        node.scalar = static_cast<float>(lag);
        nodes_.push_back(std::move(node));
        return static_cast<int>(nodes_.size()) - 1;
    }

    // ── Compile ──────────────────────────────────────────────────

    void compile() {
        int n = static_cast<int>(nodes_.size());
        values_.assign(n, kNaN);
        output_node_ = n - 1;

        for (auto& nd : nodes_) {
            nd.kernel = allocate_kernel(nd);
        }

        std::vector<int> warmup(n, 0);
        for (int i = 0; i < n; ++i) {
            int node_w = node_window(nodes_[i]);
            int max_dep = 0;
            if (nodes_[i].input_a >= 0) max_dep = std::max(max_dep, warmup[nodes_[i].input_a]);
            if (nodes_[i].input_b >= 0) max_dep = std::max(max_dep, warmup[nodes_[i].input_b]);
            warmup[i] = max_dep + node_w;
        }
        warmup_bars_ = warmup[output_node_];
        bars_seen_ = 0;
        compiled_ = true;
    }

    // ── Runtime API ──────────────────────────────────────────────

    void push_bar(FeFloat close, FeFloat volume = kNaN,
                  FeFloat open = kNaN, FeFloat high = kNaN,
                  FeFloat low = kNaN, FeFloat ret = kNaN,
                  FeFloat vwap = kNaN, FeFloat buy_vol = kNaN,
                  FeFloat sell_vol = kNaN,
                  FeFloat spot_open = kNaN, FeFloat spot_high = kNaN,
                  FeFloat spot_low = kNaN, FeFloat spot_close = kNaN,
                  FeFloat spot_volume = kNaN, FeFloat spot_quote_volume = kNaN,
                  FeFloat spot_trade_count = kNaN,
                  FeFloat spot_taker_buy_volume = kNaN,
                  FeFloat spot_taker_buy_quote_volume = kNaN,
                  FeFloat spot_ret = kNaN, FeFloat spot_px_scale = kNaN,
                  FeFloat funding_rate = kNaN,
                  FeFloat funding_interval_hours = kNaN,
                  FeFloat funding_rate_8h = kNaN) {
        assert(compiled_ && "Must call compile() before push_bar()");
        int n = static_cast<int>(nodes_.size());

        for (int i = 0; i < n; ++i) {
            auto& nd = nodes_[i];
            FeFloat a = (nd.input_a >= 0) ? values_[nd.input_a] : 0.0f;
            FeFloat b = (nd.input_b >= 0) ? values_[nd.input_b] : 0.0f;

            switch (nd.op) {
            // ── Inputs ──
            case Op::INPUT_CLOSE:    values_[i] = close;    break;
            case Op::INPUT_VOLUME:  values_[i] = volume;   break;
            case Op::INPUT_OPEN:    values_[i] = open;     break;
            case Op::INPUT_HIGH:    values_[i] = high;     break;
            case Op::INPUT_LOW:     values_[i] = low;      break;
            case Op::INPUT_RET:     values_[i] = ret;      break;
            case Op::INPUT_VWAP:    values_[i] = vwap;     break;
            case Op::INPUT_BUY_VOL: values_[i] = buy_vol;  break;
            case Op::INPUT_SELL_VOL:values_[i] = sell_vol;  break;
            case Op::INPUT_SPOT_OPEN: values_[i] = spot_open; break;
            case Op::INPUT_SPOT_HIGH: values_[i] = spot_high; break;
            case Op::INPUT_SPOT_LOW: values_[i] = spot_low; break;
            case Op::INPUT_SPOT_CLOSE: values_[i] = spot_close; break;
            case Op::INPUT_SPOT_VOLUME: values_[i] = spot_volume; break;
            case Op::INPUT_SPOT_QUOTE_VOLUME: values_[i] = spot_quote_volume; break;
            case Op::INPUT_SPOT_TRADE_COUNT: values_[i] = spot_trade_count; break;
            case Op::INPUT_SPOT_TAKER_BUY_VOLUME: values_[i] = spot_taker_buy_volume; break;
            case Op::INPUT_SPOT_TAKER_BUY_QUOTE_VOLUME: values_[i] = spot_taker_buy_quote_volume; break;
            case Op::INPUT_SPOT_RET: values_[i] = spot_ret; break;
            case Op::INPUT_SPOT_PX_SCALE: values_[i] = spot_px_scale; break;
            case Op::INPUT_FUNDING_RATE: values_[i] = funding_rate; break;
            case Op::INPUT_FUNDING_INTERVAL_HOURS: values_[i] = funding_interval_hours; break;
            case Op::INPUT_FUNDING_RATE_8H: values_[i] = funding_rate_8h; break;

            // ── P0 unary — direct calls to fe::ops scalar functions ──
            case Op::NEG:    values_[i] = fe::ops::neg(a);     break;
            case Op::ABS:    values_[i] = fe::ops::abs_op(a);  break;
            case Op::LOG:    values_[i] = fe::ops::log_op(a);  break;
            case Op::SQR:    values_[i] = fe::ops::sqr(a);     break;
            case Op::INV:    values_[i] = fe::ops::inv(a);     break;
            case Op::SIGN:   values_[i] = fe::ops::sign(a);    break;
            case Op::TANH:   values_[i] = fe::ops::tanh_op(a); break;
            case Op::SLOG1P: values_[i] = fe::ops::slog1p(a);  break;
            case Op::SQRT:      values_[i] = fe::ops::sqrt_op(a);   break;
            case Op::SIGN_SQRT: values_[i] = fe::ops::sign_sqrt(a); break;

            // ── P0 binary — direct calls to fe::ops scalar functions ──
            case Op::ADD: values_[i] = fe::ops::add(a, b);    break;
            case Op::SUB: values_[i] = fe::ops::sub(a, b);    break;
            case Op::MUL: values_[i] = fe::ops::mul(a, b);    break;
            case Op::DIV:  values_[i] = fe::ops::div_op(a, b);  break;
            case Op::FMAX: values_[i] = fe::ops::fmax_op(a, b); break;
            case Op::FMIN: values_[i] = fe::ops::fmin_op(a, b); break;

            // ── P0 scalar ──
            case Op::ADD_SCALAR: values_[i] = fe::ops::add(a, nd.scalar); break;
            case Op::SUB_SCALAR: values_[i] = fe::ops::sub(a, nd.scalar); break;
            case Op::MUL_SCALAR: values_[i] = fe::ops::mul(a, nd.scalar); break;
            case Op::DIV_SCALAR: values_[i] = fe::ops::div_op(a, nd.scalar); break;
            case Op::SCALAR_SUB: values_[i] = fe::ops::sub(nd.scalar, a); break;
            case Op::SCALAR_DIV: values_[i] = fe::ops::div_op(nd.scalar, a); break;

            // ── P1 rolling — directly using ops/ kernel classes ──
            case Op::MA:       { auto& k = std::get<fe::ops::RollingMeanKernel>(nd.kernel); k.push(a); values_[i] = k.output(); break; }
            case Op::TS_SUM:   { auto& k = std::get<fe::ops::RollingSumKernel>(nd.kernel);  k.push(a); values_[i] = k.output(); break; }
            case Op::TS_STD:   { auto& k = std::get<fe::ops::RollingStdKernel>(nd.kernel);  k.push(a); values_[i] = k.output(); break; }
            case Op::TS_VARI:  { auto& k = std::get<RollingVarComposite>(nd.kernel);        k.push(a); values_[i] = k.output(); break; }
            case Op::EMA:      { auto& k = std::get<fe::ops::EmaKernel>(nd.kernel);         k.push(a); values_[i] = k.output(); break; }
            case Op::TS_MIN:   { auto& k = std::get<fe::ops::RollingMinKernel>(nd.kernel);  k.push(a); values_[i] = k.output(); break; }
            case Op::TS_MAX:   { auto& k = std::get<fe::ops::RollingMaxKernel>(nd.kernel);  k.push(a); values_[i] = k.output(); break; }
            case Op::TS_RANK:       { auto& k = std::get<TsRankPush>(nd.kernel);            k.push(a); values_[i] = k.output(); break; }
            case Op::TREAP_TS_RANK: { auto& k = std::get<TreapTsRankPush>(nd.kernel);      k.push(a); values_[i] = k.output(); break; }
            case Op::TS_ZSCORE:{ auto& k = std::get<TsZscoreComposite>(nd.kernel);          k.push(a); values_[i] = k.output(); break; }
            case Op::DELAY:    { auto& k = std::get<fe::ops::DelayKernel>(nd.kernel);       k.push(a); values_[i] = k.output(); break; }
            case Op::TS_DIFF:  { auto& k = std::get<TsDiffComposite>(nd.kernel);            k.push(a); values_[i] = k.output(); break; }
            case Op::TS_PCT:   { auto& k = std::get<TsPctComposite>(nd.kernel);             k.push(a); values_[i] = k.output(); break; }
            case Op::PCT_CHANGE: { auto& k = std::get<TsPctComposite>(nd.kernel);           k.push(a); values_[i] = k.output(); break; }

            // ── P2 bivariate / special ──
            case Op::CORR:     { auto& k = std::get<CorrPush>(nd.kernel);            k.push(a, b); values_[i] = k.output(); break; }
            case Op::TS_COV:   { auto& k = std::get<CovPush>(nd.kernel);             k.push(a, b); values_[i] = k.output(); break; }
            case Op::TS_BETA:      { auto& k = std::get<BetaPush>(nd.kernel);            k.push(a, b); values_[i] = k.output(); break; }
            case Op::TS_INTERCEPT: { auto& k = std::get<InterceptPush>(nd.kernel);    k.push(a, b); values_[i] = k.output(); break; }
            case Op::TS_COS:       { auto& k = std::get<CosPush>(nd.kernel);          k.push(a, b); values_[i] = k.output(); break; }
            case Op::AUTOCORR:     { auto& k = std::get<AutocorrPush>(nd.kernel);     k.push(a);    values_[i] = k.output(); break; }
            case Op::TS_MINMAX_DIFF: { auto& k = std::get<TsMinMaxDiffPush>(nd.kernel); k.push(a); values_[i] = k.output(); break; }
            case Op::TS_SKEW:  { auto& k = std::get<TsSkewPush>(nd.kernel);          k.push(a); values_[i] = k.output(); break; }
            case Op::TS_KURT:  { auto& k = std::get<TsKurtPush>(nd.kernel);          k.push(a); values_[i] = k.output(); break; }
            case Op::TS_CV:    { auto& k = std::get<TsCvComposite>(nd.kernel);       k.push(a); values_[i] = k.output(); break; }
            case Op::TS_NORM:  { auto& k = std::get<TsNormComposite>(nd.kernel);     k.push(a); values_[i] = k.output(); break; }
            case Op::TS_RSI:   { auto& k = std::get<RsiPush>(nd.kernel);             k.push(a); values_[i] = k.output(); break; }
            case Op::TS_CCI:   { auto& k = std::get<CciPush>(nd.kernel);             k.push(a); values_[i] = k.output(); break; }
            case Op::TS_SUM_POS:   { auto& k = std::get<SumPosPush>(nd.kernel);       k.push(a); values_[i] = k.output(); break; }
            case Op::TS_POS_RATIO: { auto& k = std::get<PosRatioPush>(nd.kernel);     k.push(a); values_[i] = k.output(); break; }
            case Op::TS_UP_DOWN_RATIO: { auto& k = std::get<UpDownRatioPush>(nd.kernel); k.push(a); values_[i] = k.output(); break; }
            case Op::TS_GROWTH: { auto& k = std::get<TsPctComposite>(nd.kernel);     k.push(a); values_[i] = k.output(); break; }

            // ── P3 complex ──
            case Op::TS_MED:      { auto& k = std::get<TsMedPush>(nd.kernel);        k.push(a); values_[i] = k.output(); break; }
            case Op::TS_MAD:      { auto& k = std::get<TsMadPush>(nd.kernel);        k.push(a); values_[i] = k.output(); break; }
            case Op::TS_WMA:      { auto& k = std::get<TsWmaPush>(nd.kernel);        k.push(a); values_[i] = k.output(); break; }
            case Op::TS_MAX_DIFF: { auto& k = std::get<TsMaxDiffPush>(nd.kernel);    k.push(a); values_[i] = k.output(); break; }
            case Op::TS_MIN_DIFF: { auto& k = std::get<TsMinDiffPush>(nd.kernel);    k.push(a); values_[i] = k.output(); break; }
            }
        }

        ++bars_seen_;
    }

    [[nodiscard]] bool ready() const { return bars_seen_ > warmup_bars_; }

    [[nodiscard]] FeFloat output() const {
        FeFloat v = values_[output_node_];
        if (std::isinf(v) || std::isnan(v)) return 0.0f;
        return v;
    }

    [[nodiscard]] FeFloat raw_output() const { return values_[output_node_]; }

    [[nodiscard]] int warmup_bars() const { return warmup_bars_; }
    [[nodiscard]] int bars_seen() const { return bars_seen_; }
    [[nodiscard]] int num_nodes() const { return static_cast<int>(nodes_.size()); }

    void reset() {
        for (auto& nd : nodes_) {
            nd.kernel = allocate_kernel(nd);
        }
        std::fill(values_.begin(), values_.end(), kNaN);
        bars_seen_ = 0;
    }

    struct NodeInfo {
        int id;
        std::string op_name;
        int input_a;
        int input_b;
        int window;
        float scalar;
        bool is_output;
    };

    [[nodiscard]] std::vector<NodeInfo> describe() const {
        std::vector<NodeInfo> info;
        int n = static_cast<int>(nodes_.size());
        for (int i = 0; i < n; ++i) {
            const auto& nd = nodes_[i];
            info.push_back({i, op_name(nd.op),
                            nd.input_a, nd.input_b,
                            nd.window, nd.scalar,
                            i == output_node_});
        }
        return info;
    }

private:
    static std::string op_name(Op op) {
        switch (op) {
        case Op::INPUT_CLOSE:    return "INPUT_CLOSE";
        case Op::INPUT_VOLUME:  return "INPUT_VOLUME";
        case Op::INPUT_OPEN:    return "INPUT_OPEN";
        case Op::INPUT_HIGH:    return "INPUT_HIGH";
        case Op::INPUT_LOW:     return "INPUT_LOW";
        case Op::INPUT_RET:     return "INPUT_RET";
        case Op::INPUT_VWAP:    return "INPUT_VWAP";
        case Op::INPUT_BUY_VOL: return "INPUT_BUY_VOL";
        case Op::INPUT_SELL_VOL:return "INPUT_SELL_VOL";
        case Op::INPUT_SPOT_OPEN: return "INPUT_SPOT_OPEN";
        case Op::INPUT_SPOT_HIGH: return "INPUT_SPOT_HIGH";
        case Op::INPUT_SPOT_LOW: return "INPUT_SPOT_LOW";
        case Op::INPUT_SPOT_CLOSE: return "INPUT_SPOT_CLOSE";
        case Op::INPUT_SPOT_VOLUME: return "INPUT_SPOT_VOLUME";
        case Op::INPUT_SPOT_QUOTE_VOLUME: return "INPUT_SPOT_QUOTE_VOLUME";
        case Op::INPUT_SPOT_TRADE_COUNT: return "INPUT_SPOT_TRADE_COUNT";
        case Op::INPUT_SPOT_TAKER_BUY_VOLUME: return "INPUT_SPOT_TAKER_BUY_VOLUME";
        case Op::INPUT_SPOT_TAKER_BUY_QUOTE_VOLUME: return "INPUT_SPOT_TAKER_BUY_QUOTE_VOLUME";
        case Op::INPUT_SPOT_RET: return "INPUT_SPOT_RET";
        case Op::INPUT_SPOT_PX_SCALE: return "INPUT_SPOT_PX_SCALE";
        case Op::INPUT_FUNDING_RATE: return "INPUT_FUNDING_RATE";
        case Op::INPUT_FUNDING_INTERVAL_HOURS: return "INPUT_FUNDING_INTERVAL_HOURS";
        case Op::INPUT_FUNDING_RATE_8H: return "INPUT_FUNDING_RATE_8H";
        case Op::NEG:     return "NEG";
        case Op::ABS:     return "ABS";
        case Op::LOG:     return "LOG";
        case Op::SQR:     return "SQR";
        case Op::INV:     return "INV";
        case Op::SIGN:    return "SIGN";
        case Op::TANH:    return "TANH";
        case Op::SLOG1P:  return "SLOG1P";
        case Op::SQRT:      return "SQRT";
        case Op::SIGN_SQRT: return "SIGN_SQRT";
        case Op::ADD:     return "ADD";
        case Op::SUB:     return "SUB";
        case Op::MUL:     return "MUL";
        case Op::DIV:     return "DIV";
        case Op::FMAX:    return "FMAX";
        case Op::FMIN:    return "FMIN";
        case Op::ADD_SCALAR: return "ADD_SCALAR";
        case Op::SUB_SCALAR: return "SUB_SCALAR";
        case Op::MUL_SCALAR: return "MUL_SCALAR";
        case Op::DIV_SCALAR: return "DIV_SCALAR";
        case Op::SCALAR_SUB: return "SCALAR_SUB";
        case Op::SCALAR_DIV: return "SCALAR_DIV";
        case Op::MA:       return "MA";
        case Op::TS_SUM:   return "TS_SUM";
        case Op::TS_STD:   return "TS_STD";
        case Op::TS_VARI:  return "TS_VARI";
        case Op::EMA:      return "EMA";
        case Op::TS_MIN:   return "TS_MIN";
        case Op::TS_MAX:   return "TS_MAX";
        case Op::TS_RANK:       return "TS_RANK";
        case Op::TREAP_TS_RANK: return "TREAP_TS_RANK";
        case Op::TS_ZSCORE:return "TS_ZSCORE";
        case Op::DELAY:    return "DELAY";
        case Op::TS_DIFF:  return "TS_DIFF";
        case Op::TS_PCT:   return "TS_PCT";
        case Op::PCT_CHANGE: return "PCT_CHANGE";
        case Op::CORR:     return "CORR";
        case Op::TS_COV:   return "TS_COV";
        case Op::TS_BETA:      return "TS_BETA";
        case Op::TS_INTERCEPT: return "TS_INTERCEPT";
        case Op::TS_COS:       return "TS_COS";
        case Op::TS_CV:        return "TS_CV";
        case Op::TS_NORM:      return "TS_NORM";
        case Op::TS_RSI:       return "TS_RSI";
        case Op::TS_CCI:       return "TS_CCI";
        case Op::TS_SUM_POS:       return "TS_SUM_POS";
        case Op::TS_POS_RATIO:     return "TS_POS_RATIO";
        case Op::TS_UP_DOWN_RATIO: return "TS_UP_DOWN_RATIO";
        case Op::TS_GROWTH:    return "TS_GROWTH";
        case Op::AUTOCORR:     return "AUTOCORR";
        case Op::TS_MINMAX_DIFF: return "TS_MINMAX_DIFF";
        case Op::TS_SKEW:  return "TS_SKEW";
        case Op::TS_KURT:  return "TS_KURT";
        case Op::TS_MED:   return "TS_MED";
        case Op::TS_MAD:   return "TS_MAD";
        case Op::TS_WMA:   return "TS_WMA";
        case Op::TS_MAX_DIFF: return "TS_MAX_DIFF";
        case Op::TS_MIN_DIFF: return "TS_MIN_DIFF";
        default:           return "UNKNOWN";
        }
    }

    std::vector<FactorNode> nodes_;
    std::vector<FeFloat> values_;
    int output_node_ = 0;
    int warmup_bars_ = 0;
    int bars_seen_ = 0;
    bool compiled_ = false;

    static int node_window(const FactorNode& nd) {
        switch (nd.op) {
        case Op::MA: case Op::TS_SUM: case Op::TS_STD: case Op::TS_VARI:
        case Op::EMA: case Op::TS_MIN: case Op::TS_MAX:
        case Op::TS_RANK: case Op::TREAP_TS_RANK: case Op::TS_ZSCORE:
        case Op::CORR: case Op::TS_COV: case Op::TS_BETA: case Op::TS_INTERCEPT: case Op::TS_COS:
        case Op::TS_CV: case Op::TS_NORM: case Op::TS_RSI: case Op::TS_CCI:
        case Op::TS_SUM_POS: case Op::TS_POS_RATIO: case Op::TS_UP_DOWN_RATIO:
        case Op::TS_MINMAX_DIFF: case Op::TS_SKEW: case Op::TS_KURT:
        case Op::TS_MED: case Op::TS_MAD: case Op::TS_WMA:
        case Op::TS_MAX_DIFF: case Op::TS_MIN_DIFF:
            return nd.window;
        case Op::DELAY: case Op::TS_DIFF: case Op::TS_PCT: case Op::PCT_CHANGE: case Op::TS_GROWTH:
            return nd.window;
        case Op::AUTOCORR:
            return nd.window + static_cast<int>(nd.scalar);
        default:
            return 0;
        }
    }

    static KernelVar allocate_kernel(const FactorNode& nd) {
        auto w = static_cast<std::uint32_t>(nd.window);
        switch (nd.op) {
        case Op::MA:       return fe::ops::RollingMeanKernel(w);
        case Op::TS_SUM:   return fe::ops::RollingSumKernel(w);
        case Op::TS_STD:   return fe::ops::RollingStdKernel(w);
        case Op::TS_VARI:  return RollingVarComposite(nd.window);
        case Op::EMA:      return fe::ops::EmaKernel(w);
        case Op::TS_MIN:   return fe::ops::RollingMinKernel(w);
        case Op::TS_MAX:   return fe::ops::RollingMaxKernel(w);
        case Op::TS_RANK:       return TsRankPush(nd.window);
        case Op::TREAP_TS_RANK: return TreapTsRankPush(nd.window);
        case Op::TS_ZSCORE: return TsZscoreComposite(nd.window);
        case Op::DELAY:    return fe::ops::DelayKernel(w);
        case Op::TS_DIFF:  return TsDiffComposite(nd.window);
        case Op::TS_PCT:   return TsPctComposite(nd.window);
        case Op::PCT_CHANGE: return TsPctComposite(nd.window);
        case Op::CORR:     return CorrPush(nd.window);
        case Op::TS_COV:   return CovPush(nd.window);
        case Op::TS_BETA:      return BetaPush(nd.window);
        case Op::TS_INTERCEPT: return InterceptPush(nd.window);
        case Op::TS_COS:       return CosPush(nd.window);
        case Op::TS_CV:        return TsCvComposite(nd.window);
        case Op::TS_NORM:      return TsNormComposite(nd.window);
        case Op::TS_RSI:       return RsiPush(nd.window);
        case Op::TS_CCI:       return CciPush(nd.window);
        case Op::TS_SUM_POS:   return SumPosPush(nd.window);
        case Op::TS_POS_RATIO:     return PosRatioPush(nd.window);
        case Op::TS_UP_DOWN_RATIO: return UpDownRatioPush(nd.window);
        case Op::TS_GROWTH:    return TsPctComposite(nd.window);
        case Op::AUTOCORR:     return AutocorrPush(nd.window, static_cast<int>(nd.scalar));
        case Op::TS_MINMAX_DIFF: return TsMinMaxDiffPush(nd.window);
        case Op::TS_SKEW:  return TsSkewPush(nd.window);
        case Op::TS_KURT:  return TsKurtPush(nd.window);
        case Op::TS_MED:   return TsMedPush(nd.window);
        case Op::TS_MAD:   return TsMadPush(nd.window);
        case Op::TS_WMA:   return TsWmaPush(nd.window);
        case Op::TS_MAX_DIFF: return TsMaxDiffPush(nd.window);
        case Op::TS_MIN_DIFF: return TsMinDiffPush(nd.window);
        default:           return std::monostate{};
        }
    }
};

}  // namespace fe::runtime
