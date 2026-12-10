from locust import FastHttpUser, task, constant

class StaticSiteUser(FastHttpUser):
    wait_time = constant(0)

    @task
    def hit_site(self):
        self.client.get("/")
