class ServiceError(Exception):
    def __init__(self, status, code, message, *, headers=None, request_id=None):
        super().__init__(code)
        self.status = status
        self.code = code
        self.message = message
        self.headers = dict(headers or {})
        self.request_id = request_id

    def body(self):
        error = {"code": self.code, "message": self.message}
        if self.request_id:
            error["request_id"] = self.request_id
        return {"error": error}
