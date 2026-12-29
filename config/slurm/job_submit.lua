-- spark-booking Slurm job_submit plugin (pure Lua 5.1, no external dependencies)
local STATE_FILE = "/run/spark-booking/slurm_active.env"
local DEFAULT_WEB = "http://127.0.0.1:8080"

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
    return slurm.SUCCESS
end
