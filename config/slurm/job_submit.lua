-- spark-booking Slurm job_submit plugin (pure Lua 5.1, no external dependencies)
local STATE_FILE = "/run/spark-booking/slurm_active.env"
local DEFAULT_WEB = "http://127.0.0.1:8080"
local GPU_MIN_MEM_MB = 30720 -- 30 GiB minimum memory for GPU jobs on unified memory host

local function read_state()
    local st = {
        active_uid = -1,
        active_user = "",
        active_end_ts = 0,
        web_url = DEFAULT_WEB,
    }
    local f = io.open(STATE_FILE, "r")
    if not f then
        return st
    end
    for line in f:lines() do
        local k, v = string.match(line, "^([A-Z0-9_]+)=(.*)$")
        if v ~= nil then
            v = string.gsub(v, "\r$", "")
        end
        if k == "ACTIVE_UID" then
            st.active_uid = tonumber(v) or -1
        elseif k == "ACTIVE_USER" then
            st.active_user = v
        elseif k == "ACTIVE_END_TS" then
            st.active_end_ts = tonumber(v) or 0
        elseif k == "WEB_URL" and v ~= "" then
            st.web_url = v
        end
    end
    f:close()
    return st
end

local function is_val_set(v)
    return v ~= nil and v ~= slurm.NO_VAL and v ~= slurm.NO_VAL64
end

local function fmt_mem_mb(mb)
    if mb == nil or mb <= 0 then
        return "0M"
    end
    if mb >= 1024 and mb % 1024 == 0 then
        return string.format("%dG", math.floor(mb / 1024))
    elseif mb >= 1024 then
        return string.format("%.1fG", mb / 1024)
    end
    return string.format("%dM", math.floor(mb))
end

local function count_gpu_in_spec(spec)
    if type(spec) ~= "string" or spec == "" then
        return 0
    end
    local total = 0
    for item in string.gmatch(spec, "[^,]+") do
        local trimmed = string.match(item, "^%s*(.-)%s*$")
        local lower = string.lower(trimmed)
        -- Match forms: gpu, gpu:2, gpu:gb10:1, gres:gpu:1, gres/gpu:gb10:1, gpu=1, etc.
        local is_gpu = (
            lower == "gpu"
            or string.match(lower, "^gpu[:=]") ~= nil
            or string.match(lower, "^gres[:/]gpu$") ~= nil
            or string.match(lower, "^gres[:/]gpu[:=]") ~= nil
        )
        if is_gpu then
            local tail = string.match(lower, "[:=](%d+)$")
            if tail ~= nil then
                total = total + (tonumber(tail) or 0)
            else
                total = total + 1
            end
        end
    end
    return total
end

local function get_requested_gpu_count(desc)
    if desc == nil then
        return 0
    end
    local fields = {
        desc.tres_per_node,
        desc.tres_per_job,
        desc.tres_per_socket,
        desc.tres_per_task,
        desc.gres,
        desc.tres_req_str,
    }
    local max_cnt = 0
    for i = 1, 6 do
        local c = count_gpu_in_spec(fields[i])
        if c > max_cnt then
            max_cnt = c
        end
    end
    return max_cnt
end

local function estimate_node_cpus(job_desc, job_rec)
    local best = 0
    local function consider(v)
        if is_val_set(v) and v > 0 then
            local n = math.floor(v)
            if n > best then
                best = n
            end
        end
    end

    consider(job_desc.min_cpus)
    local nt = job_desc.num_tasks
    local cpt = job_desc.cpus_per_task
    if is_val_set(nt) and nt > 0 and is_val_set(cpt) and cpt > 0 then
        consider(nt * cpt)
    end
    consider(cpt)
    consider(nt)

    if best < 1 and job_rec ~= nil then
        consider(job_rec.min_cpus)
        local rnt = job_rec.num_tasks
        local rcpt = job_rec.cpus_per_task
        if is_val_set(rnt) and rnt > 0 and is_val_set(rcpt) and rcpt > 0 then
            consider(rnt * rcpt)
        end
        consider(rcpt)
        consider(rnt)
    end

    if best < 1 then
        return 1
    end
    return best
end

local function enforce_gpu_min_memory(job_desc, job_rec, is_modify)
    local gpu_cnt = get_requested_gpu_count(job_desc)
    if is_modify and gpu_cnt == 0 and job_rec ~= nil then
        gpu_cnt = get_requested_gpu_count(job_rec)
    end
    if gpu_cnt <= 0 then
        return
    end

    if is_val_set(job_desc.min_mem_per_node) then
        local orig = math.floor(job_desc.min_mem_per_node)
        if orig > 0 and orig < GPU_MIN_MEM_MB then
            job_desc.min_mem_per_node = GPU_MIN_MEM_MB
            slurm.log_user(
                "spark-booking: 统一内存架构下申请 GPU 的作业至少需要 30G 内存（原申请 %s），已强制调整为 30G。",
                fmt_mem_mb(orig)
            )
        end
        return
    end

    if is_val_set(job_desc.min_mem_per_cpu) then
        local per_cpu = math.floor(job_desc.min_mem_per_cpu)
        if per_cpu > 0 then
            local eff_cpus = estimate_node_cpus(job_desc, job_rec)
            local total_mb = per_cpu * eff_cpus
            if total_mb < GPU_MIN_MEM_MB then
                job_desc.min_mem_per_node = GPU_MIN_MEM_MB
                slurm.log_user(
                    "spark-booking: 统一内存架构下申请 GPU 的作业至少需要 30G 内存（原 --mem-per-cpu=%s × %d 核 = %s），已强制调整为 --mem=30G。",
                    fmt_mem_mb(per_cpu),
                    eff_cpus,
                    fmt_mem_mb(total_mb)
                )
            end
        end
        return
    end

    if type(job_desc.mem_per_tres) == "string" and job_desc.mem_per_tres ~= "" then
        local parts = {}
        local changed = false
        local old_mb_info = nil
        local new_per_gpu = math.ceil(GPU_MIN_MEM_MB / gpu_cnt)
        for item in string.gmatch(job_desc.mem_per_tres, "[^,]+") do
            local trimmed = string.match(item, "^%s*(.-)%s*$")
            local prefix, num_str = string.match(trimmed, "^([Gg][Rr][Ee][Ss][:/][Gg][Pp][Uu]):(%d+)$")
            if prefix == nil then
                prefix, num_str = string.match(trimmed, "^([Gg][Pp][Uu]):(%d+)$")
            end
            if prefix ~= nil and num_str ~= nil then
                local mb = tonumber(num_str) or 0
                if mb > 0 and (mb * gpu_cnt) < GPU_MIN_MEM_MB then
                    old_mb_info = mb
                    table.insert(parts, string.format("%s:%d", prefix, new_per_gpu))
                    changed = true
                else
                    table.insert(parts, trimmed)
                end
            else
                table.insert(parts, trimmed)
            end
        end
        if changed then
            job_desc.mem_per_tres = table.concat(parts, ",")
            slurm.log_user(
                "spark-booking: 统一内存架构下申请 GPU 的作业至少需要 30G 内存（原 --mem-per-gpu=%s × %d），已强制调整为 %s/GPU。",
                fmt_mem_mb(old_mb_info),
                gpu_cnt,
                fmt_mem_mb(new_per_gpu)
            )
        end
    end
end

function slurm_job_submit(job_desc, part_list, submit_uid)
    if submit_uid == 0 then
        return slurm.SUCCESS
    end
    local st = read_state()
    if st.active_uid ~= submit_uid then
        local holder = (st.active_user ~= "" and st.active_user) or "空闲（无人预约）"
        slurm.log_user(
            "spark-booking: 当前未处于你的有效预约时段（当前预约人员：%s），禁止提交作业。请先前往 %s 预约。",
            holder,
            st.web_url
        )
        return slurm.ESLURM_ACCESS_DENIED
    end
    local now = os.time()
    if st.active_end_ts <= now then
        slurm.log_user("spark-booking: 你的预约已到期，禁止提交新作业。")
        return slurm.ESLURM_ACCESS_DENIED
    end
    local rem_min = math.floor((st.active_end_ts - now) / 60)
    if rem_min < 1 then
        rem_min = 1
    end
    -- Clamp job walltime to remaining reservation duration
    local tl = job_desc.time_limit
    if tl == nil or tl == 0 or tl == slurm.NO_VAL or tl == slurm.INFINITE or tl > rem_min then
        local orig_tag = "INF"
        if tl ~= nil and tl ~= 0 and tl ~= slurm.NO_VAL and tl ~= slurm.INFINITE then
            orig_tag = tostring(math.floor(tl))
        end
        job_desc.time_limit = rem_min
        job_desc.admin_comment = "spark_auto_clamped:" .. orig_tag
        slurm.log_user(
            "spark-booking: 已将作业最大运行时长自动对齐到当前预约剩余时间（%d 分钟）。",
            rem_min
        )
    end
    enforce_gpu_min_memory(job_desc, nil, false)
    return slurm.SUCCESS
end

function slurm_job_modify(job_desc, job_rec, part_list, modify_uid)
    if modify_uid == 0 then
        return slurm.SUCCESS
    end
    local st = read_state()
    local now = os.time()
    if st.active_uid ~= modify_uid or st.active_end_ts <= now then
        slurm.log_user(
            "spark-booking: 当前未处于你的有效预约时段，禁止修改作业。请前往 %s 查看预约。",
            st.web_url
        )
        return slurm.ESLURM_ACCESS_DENIED
    end
    local rem_min = math.max(1, math.floor((st.active_end_ts - now) / 60))
    local tl = job_desc.time_limit
    if tl ~= nil and tl ~= slurm.NO_VAL then
        if tl == 0 or tl == slurm.INFINITE or tl > rem_min then
            local orig_tag = "INF"
            if tl ~= 0 and tl ~= slurm.INFINITE then
                orig_tag = tostring(math.floor(tl))
            end
            job_desc.time_limit = rem_min
            job_desc.admin_comment = "spark_auto_clamped:" .. orig_tag
            slurm.log_user(
                "spark-booking: 已将修改后的作业最大运行时长限制为剩余预约时间（%d 分钟）。",
                rem_min
            )
        else
            job_desc.admin_comment = ""
        end
    end
    enforce_gpu_min_memory(job_desc, job_rec, true)
    return slurm.SUCCESS
end
