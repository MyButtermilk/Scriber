// Scriber bridge: no exception may cross the C/Rust boundary.
#include "scriber_localvqe_api.inc"
#include "ggml-cpu.h"
#include <memory>

namespace {
struct Session {
    localvqe_ctx_t model = 0;
    ggml_threadpool_t workers = nullptr;

    ~Session() {
        // Backend borrows the pool. The Rust owner serializes all graph calls
        // and drops the session only after the last synchronous hop returned.
        localvqe_free(model);
        ggml_threadpool_free(workers);
    }
};
}

extern "C" uintptr_t scriber_vqe_new(const char* path, int threads) noexcept {
    try {
        if (!path || threads < 1 || threads > 4) return 0;
        const auto options = localvqe_options_new();
        if (!options) return 0;
        struct cleanup {
            uintptr_t value;
            ~cleanup() { localvqe_options_free(value); }
        } guard{options};
        if (localvqe_options_set_model_path(options, path) != 0 ||
            localvqe_options_set_threads(options, threads) != 0) return 0;

        auto session = std::make_unique<Session>();
        session->model = localvqe_new_with_options(options);
        const auto model = session->model;
        if (!model || localvqe_sample_rate(model) != 16000 ||
            localvqe_hop_length(model) != 256 || localvqe_fft_size(model) != 512) return 0;

        auto backend = reinterpret_cast<localvqe_ctx*>(model)->graph_model.backend;
        if (!backend || !ggml_backend_is_cpu(backend)) return 0;
        // Without an explicit pool, ggml creates and joins workers for each
        // 16 ms hop. Reuse them and sleep on the condition between hops.
        auto params = ggml_threadpool_params_default(threads);
        params.poll = 0;
        session->workers = ggml_threadpool_new(&params);
        if (!session->workers) return 0;
        ggml_backend_cpu_set_threadpool(backend, session->workers);
        return reinterpret_cast<uintptr_t>(session.release());
    } catch (...) { return 0; }
}

extern "C" int scriber_vqe_process(uintptr_t ctx, const float* mic,
                                 const float* render, float* out) noexcept {
    if (!ctx) return -1;
    try {
        const auto model = reinterpret_cast<Session*>(ctx)->model;
        return localvqe_process_frame_f32(model, mic, render, 256, out);
    } catch (...) { return -1; }
}

extern "C" void scriber_vqe_free(uintptr_t ctx) noexcept {
    delete reinterpret_cast<Session*>(ctx);
}
